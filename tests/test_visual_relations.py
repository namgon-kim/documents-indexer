from indexer.visual_relations import apply_visual_relations, preserve_visual_relations


def layout(x, y):
    return {'space': 'pptx_emu', 'left': x, 'top': y, 'width': 100, 'height': 100,
            'container_width': 1000, 'container_height': 1000}


def test_pptx_relation_is_inferred_only_with_unambiguous_nearby_image():
    location = {'kind': 'pptx_slide', 'slide': 1}
    text = {'element_id': 'e1', 'kind': 'paragraph', 'text': '설명', 'office_location': location, 'layout': layout(100, 100)}
    image = {'element_id': 'e2', 'source_origin': 'native_image', 'asset_id': 'x', 'visual_id': 'v1',
             'office_location': location, 'layout': layout(210, 100)}
    apply_visual_relations([text, image])
    assert text['related_images'][0]['type'] == 'nearby'
    assert text['related_images'][0]['origin'] == 'inferred'
    ambiguous = {**image, 'element_id': 'e3', 'visual_id': 'v2', 'layout': layout(0, 100)}
    text.pop('related_images')
    apply_visual_relations([text, image, ambiguous])
    assert 'related_images' not in text


def test_existing_relation_is_remapped_without_fabricating_excluded_links():
    old = [{'element_id': 'e1', 'related_images': [{'element_id': 'e2', 'type': 'nearby', 'origin': 'inferred'}]},
           {'element_id': 'e2', 'source_origin': 'native_image'}]
    new = [{'element_id': 'e10', 'previous_element_id': 'e1'},
           {'element_id': 'e11', 'previous_element_id': 'e2', 'source_origin': 'native_image'}]
    preserve_visual_relations(new, old)
    assert new[0]['related_images'][0]['element_id'] == 'e11'
    new[1]['image_policy'] = 'exclude'
    preserve_visual_relations(new, old)
    assert new[0]['related_images'][0]['element_id'] == 'e11'


