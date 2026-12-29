"""PaddleOCR-VL serving API adapter."""

import base64
import io
import json
import re
from html import escape

import httpx
from bs4 import BeautifulSoup, NavigableString
from PIL import Image, ImageOps, UnidentifiedImageError

from indexer.contracts import IndexerError
from indexer.parsing.contracts import ParseResult, call_timeout, send_cleared, sync_transport_error
from indexer.parsing.normalization import parse_table_html

# The white margin added to an image file before it is sent, on each side, as a share of the width (left, right) and of
# the height (top, bottom). Layout detection misses a figure that fills the whole picture and returns the title alone;
# the detector resizes every input to one fixed size, so the margin that helps is a share, not a number of pixels.
# Measured, not a provider's figure (#82): pictures that were missed were read with 5% to 20%.
IMAGE_MARGIN = 0.10


def _with_margin(data):
    """The image with `IMAGE_MARGIN` of white around it, as (bytes, its size, the margin), all as stored: the file's
    orientation tag is kept, so the provider turns the padded picture as it would have turned the original."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            jpeg, exif, profile = image.format == "JPEG", image.info.get("exif"), image.info.get("icc_profile")
            if image.mode.startswith("I"):  # 16 bits a pixel
                image, profile = image.convert("I").point(lambda value: value / 256).convert("L"), None
            elif image.mode == "1":
                image = image.convert("L")
            elif image.mode == "P":
                image = image.convert("RGBA" if "transparency" in image.info else "RGB")
            elif image.mode not in {"L", "LA", "RGB", "RGBA"}:
                image, profile = image.convert("RGB"), None
            margin = (round(image.width * IMAGE_MARGIN), round(image.height * IMAGE_MARGIN))
            padded = ImageOps.expand(image, border=margin, fill="white")
            output = io.BytesIO()
            keep = {key: value for key, value in (("exif", exif), ("icc_profile", profile)) if value}
            padded.save(output, "JPEG" if jpeg else "PNG", **({"quality": 95, "subsampling": 0} if jpeg else {}), **keep)
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
        raise IndexerError("PARSER_INPUT_UNSUPPORTED", "이미지 파일을 읽을 수 없습니다.", 422) from error
    return output.getvalue(), padded.size, margin


def _without_margin(box, page, sent, margin):
    """A box and page size of the padded image as those of the original one. The answer's page is the image as sent,
    or turned a quarter (its orientation tag): anything else leaves where the box lies unknown, so none is given."""
    if page == sent:
        left, top = margin
    elif page == sent[::-1]:
        top, left = margin
    else:
        return None, (None, None)
    width, height = page[0] - 2 * left, page[1] - 2 * top
    if not (isinstance(box, list) and len(box) == 4 and all(isinstance(value, (int, float)) for value in box)):
        return None, (width, height)
    x0, x1 = (min(max(value - left, 0), width) for value in (box[0], box[2]))
    y0, y1 = (min(max(value - top, 0), height) for value in (box[1], box[3]))
    return ([x0, y0, x1, y1] if x0 < x1 and y0 < y1 else None), (width, height)


class PaddleVLParser:

    def __init__(self, config, client):
        self.config = config
        self.client = client
        try:
            self.image_timeout_seconds = float(config.options.get('image_timeout_seconds', 90))
            if not 1 <= self.image_timeout_seconds <= 3600:
                raise ValueError
        except (TypeError, ValueError) as error:
            raise IndexerError('INVALID_SETTINGS', '이미지 요청 제한 시간은 1~3,600초로 설정해 주세요.', 422) from error
        self.image_timeout_seconds = min(self.image_timeout_seconds, config.sync_timeout)

    def parse(self, request):
        if request.format.lower() not in {"pdf", "png", "jpg", "jpeg"}:
            raise IndexerError("PARSER_FORMAT_UNSUPPORTED", "PaddleOCR-VL은 현재 PDF만 지원합니다. 다른 형식은 다른 문서 분석 모델을 사용해 주세요.", 415)
        if request.dpi is not None:
            raise IndexerError("DPI_UNSUPPORTED", "PaddleOCR-VL PDF 요청은 DPI 설정을 지원하지 않습니다. DPI를 비워 주세요.", 422)
        options = {}
        for key, value in self.config.options.items():
            if key in {"endpoint_path", "image_timeout_seconds"}:
                continue
            if key.lower() in {"file", "filetype"}:
                raise IndexerError("INVALID_SETTINGS", "파일과 파일 형식은 추가 API 옵션으로 지정할 수 없습니다.", 422)
            try:
                options[key] = json.loads(value)
            except (ValueError, TypeError):
                options[key] = value
        if request.format.lower() in {'png', 'jpg', 'jpeg'} or request.ocr == 'force':
            # Nothing else reads the pictures of an image file or of a page read by forced OCR (a scan: its pictures are
            # not sent alone, `ingestion.routes.layout`), and the provider's defaults leave image and chart blocks
            # unread. A digital page's pictures go to the image parser, so they are not read here a second time.
            options.setdefault('useOcrForImageBlock', True)
            options.setdefault('useChartRecognition', True)
        data, sent, margin = request.path.read_bytes(), None, None
        if request.format.lower() != "pdf":
            data, sent, margin = _with_margin(data)
        payload = {**options, "file": base64.b64encode(data).decode("ascii"),
                   "fileType": 0 if request.format.lower() == "pdf" else 1, "visualize": options.get("visualize", False)}
        headers = {"Authorization": f"Bearer {self.config.api_key}"} if self.config.api_key else {}
        endpoint_path = self.config.options.get("endpoint_path", "/ocr/vl/layout-parsing")
        if not endpoint_path.startswith("/") or endpoint_path.startswith("//") or "?" in endpoint_path or "#" in endpoint_path:
            raise IndexerError("INVALID_SETTINGS", "모델 API 요청 경로를 확인해 주세요.", 422)
        try:
            response = send_cleared(self.client, request.before_send, "POST",
                                    self.config.base_url.rstrip("/") + endpoint_path, headers=headers, json=payload,
                                    timeout=call_timeout(request.timeout_seconds, self.config.sync_timeout))
            response.raise_for_status()
            raw = response.json()
        except httpx.TransportError as error:
            raise sync_transport_error(error) from error
        except httpx.HTTPStatusError as error:
            code = error.response.status_code
            advice = ("인증 설정을 확인해 주세요." if code in (401, 403) else
                      "모델 API의 전체 요청 주소를 확인해 주세요. 게이트웨이 문서 주소가 아닌 파싱 경로가 필요합니다."
                      if code in (301, 302, 303, 307, 308) else "모델 API 주소와 서버 상태를 확인해 주세요.")
            raise IndexerError("PARSER_HTTP_ERROR", f"문서 파싱 요청에 실패했습니다 (HTTP {code}). {advice}", 502) from error
        except (ValueError, httpx.HTTPError) as error:
            raise IndexerError("PARSE_RESPONSE_INVALID", "모델 API 응답 또는 연결을 확인할 수 없습니다.", 503) from error
        if not isinstance(raw, dict) or raw.get("errorCode") != 0 or not isinstance(raw.get("result"), dict):
            raise IndexerError("PARSE_RESPONSE_INVALID", "모델 API가 유효한 결과를 반환하지 않았습니다.", 502)
        pages = raw["result"].get("layoutParsingResults")
        if not isinstance(pages, list) or (request.page_count is not None and len(pages) > request.page_count):
            raise IndexerError("PARSE_RESPONSE_INVALID", "파싱 결과의 페이지 범위가 올바르지 않습니다.", 502)
        elements = []
        for page_number, page in enumerate(pages, 1):
            parsed = page.get("prunedResult") if isinstance(page, dict) else None
            blocks = parsed.get("parsing_res_list") if isinstance(parsed, dict) else None
            if not isinstance(blocks, list):
                raise IndexerError("PARSE_RESPONSE_INVALID", "페이지의 파싱 요소를 확인할 수 없습니다.", 502)
            for block in blocks:
                if not isinstance(block, dict) or not isinstance(block.get("block_content"), str) or not isinstance(block.get("block_label"), str):
                    raise IndexerError("PARSE_RESPONSE_INVALID", "파싱 요소 형식이 올바르지 않습니다.", 502)
                label, content = block["block_label"], block["block_content"]
                category = {"doc_title": "heading", "paragraph_title": "heading", "text": "paragraph",
                            "table": "table", "image": "figure", "chart": "chart",
                            "header": "page_header", "footer": "page_footer", "number": "page_number"}.get(label, label)
                if category == 'figure' and (re.fullmatch(r'!\[[^]]*\]\([^)]+\)', content.strip())
                        or re.fullmatch(r'(?:[\w./-]+)\.(?:png|jpe?g|webp)', content.strip(), re.IGNORECASE)):
                    content = ''
                html = content if category == "table" and "<table" in content.lower() else ""
                if html and "\\n" in html:
                    soup = parse_table_html(html)
                    for node in list(soup.find_all(string=True)):
                        if "\\n" in node:
                            node.replace_with(NavigableString(str(node).replace("\\n", "\n")))
                    html = str(soup)
                if category == "heading":
                    html = f"<h1>{escape(content)}</h1>"
                box, size = block.get("block_bbox"), (parsed.get("width"), parsed.get("height"))
                if sent:
                    box, size = _without_margin(box, size, sent, margin)
                elements.append({"id": block.get("block_id"), "page": page_number, "category": category,
                                 "content": {"text": content, "html": html}, "coordinates": box,
                                 "_provider": "paddle_vl", "_source_label": label,
                                 "_page_width": size[0], "_page_height": size[1]})
            if request.progress:
                request.progress(page_number, request.page_count)
        if margin:  # the stored answer's boxes are of the padded image
            raw = {**raw, "inputMargin": {"x": margin[0], "y": margin[1]}}
        # The API returns ordered results, but does not identify omitted source pages.
        # When the count differs, positional page assignments cannot be verified.
        unavailable = (set(range(1, request.page_count + 1))
                       if request.page_count and len(pages) != request.page_count else set())
        if unavailable:
            elements = []
        textless = any(item["category"] in {"figure", "chart"} and not BeautifulSoup(item["content"]["text"], "html.parser").get_text(" ", strip=True) for item in elements)
        if textless:
            raw = {**raw, "warnings": ["글자가 확인되지 않은 이미지가 있습니다. 그림 속 글자는 모델 설정과 인식 결과에 따라 누락될 수 있습니다."]}
        return ParseResult("paddle_vl", elements, raw, unavailable=unavailable, incomplete=bool(unavailable))
