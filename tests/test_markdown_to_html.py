"""A description's Markdown as HTML, with the raw HTML in it dropped."""

from pyopds2_openlibrary import markdown_to_html


class TestMarkdown:
    def test_plain_text_is_a_paragraph(self):
        assert markdown_to_html("Hello world") == "<p>Hello world</p>"

    def test_a_blank_line_starts_a_paragraph(self):
        assert markdown_to_html("One.\n\nTwo.") == "<p>One.</p>\n<p>Two.</p>"

    def test_windows_line_ends_are_line_ends(self):
        assert markdown_to_html("One.\r\n\r\nTwo.") == "<p>One.</p>\n<p>Two.</p>"

    def test_emphasis_and_links_are_kept(self):
        assert markdown_to_html("**A** *b* [c](https://example.org)") == (
            '<p><strong>A</strong> <em>b</em> <a href="https://example.org">c</a></p>'
        )

    def test_lists(self):
        assert markdown_to_html("- one\n- two\n\n1. a\n2. b") == (
            "<ul>\n<li>one</li>\n<li>two</li>\n</ul>\n<ol>\n<li>a</li>\n<li>b</li>\n</ol>"
        )

    def test_headings_rules_and_quotes(self):
        assert markdown_to_html("## Heading\nBody\n\n----\n\n> quoted") == (
            "<h2>Heading</h2>\n<p>Body</p>\n<hr />\n<blockquote>\n<p>quoted</p>\n</blockquote>"
        )

    def test_an_image_is_its_alternative_text(self):
        assert markdown_to_html("See ![a map](https://example.org/map.png).") == "<p>See a map.</p>"

    def test_a_script_link_is_not_a_link(self):
        assert "href" not in markdown_to_html("[x](javascript:alert(1))")

    def test_text_that_looks_like_markup_is_escaped(self):
        assert markdown_to_html("a < b & c > d") == "<p>a &lt; b &amp; c &gt; d</p>"


class TestRawHtml:
    def test_an_inline_tag_goes_and_its_text_stays(self):
        assert markdown_to_html('Some <b>bold</b> and <a href="x">linked</a> text') == (
            "<p>Some bold and linked text</p>"
        )

    def test_a_br_is_a_line_break(self):
        assert markdown_to_html("One<br>two") == "<p>One<br />\ntwo</p>"

    def test_a_raw_block_keeps_its_paragraphs_and_breaks(self):
        assert markdown_to_html("<p>One</p><p>Two &amp; three<br/>four</p>") == (
            "<p>One</p>\n<p>Two &amp; three<br />\nfour</p>"
        )

    def test_attributes_go_with_their_tags(self):
        assert markdown_to_html('<div onclick="x()">\nblock\n</div>\n\nAfter') == "<p>block</p>\n<p>After</p>"

    def test_a_script_goes_with_what_it_holds(self):
        assert markdown_to_html("<script>alert(1)</script>") == ""
        assert markdown_to_html("<p>A<script>alert(1)</script>B</p>") == "<p>AB</p>"
        assert "alert" not in markdown_to_html("Inline <script>alert(1)</script> after")

    def test_a_comment_alone_is_nothing(self):
        assert markdown_to_html("<!-- comment -->") == ""

    def test_no_raw_tag_survives(self):
        html = markdown_to_html('<img src=x onerror="alert(1)"> <iframe src="https://example.org"></iframe>')
        assert "<img" not in html and "<iframe" not in html and "onerror" not in html
