from qt_finance.pages import markdown_to_html


def test_help_markdown_renders_title_bullets_bold_and_escapes():
    html = markdown_to_html('预算', '- 第一项\n- **第二项**\n\n普通 <金额> & 说明')
    assert '<h2>预算</h2>' in html
    assert '<ul><li>第一项</li><li><b>第二项</b></li></ul>' in html
    assert '普通 &lt;金额&gt; &amp; 说明' in html


def test_help_markdown_keeps_paragraphs_separate():
    html = markdown_to_html('标题', '第一段\n\n第二段')
    assert html.count('<p>') == 2
