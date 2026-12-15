// An answer body (Markdown, contract 9.1) on screen. The text comes from a model and from documents, so nothing in it
// is run or fetched: raw HTML shows as the text it is (react-markdown's default), a link is its text and an image its
// description. Line breaks are kept, as answers stored as plain text have them.
import Markdown from "react-markdown";
import type { Components } from "react-markdown";
import remarkBreaks from "remark-breaks";
import remarkGfm from "remark-gfm";

const COMPONENTS: Components = {
  a: ({ children }) => <span>{children}</span>,
  img: ({ alt }) => <span>{alt}</span>,
  table: ({ node: _node, ...props }) => <div className="answer-table"><table {...props}/></div>,
};

export function AnswerBody({ text }: { text: string }) {
  // One "~" is a range in the documents ("10~20명"), not strikethrough.
  return <div className="answer-markdown">
    <Markdown remarkPlugins={[[remarkGfm, { singleTilde: false }], remarkBreaks]} components={COMPONENTS}>{text}</Markdown>
  </div>;
}
