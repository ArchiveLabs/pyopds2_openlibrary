"""The browsing categories, their subcategories and the reading interests
(``browsing.py``): what the front page lists, what a category's page offers,
and what a new reader is asked to pick."""
from __future__ import annotations

from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pyopds2_openlibrary as openlibrary
from pyopds2_openlibrary import OpenLibraryDataProvider
from pyopds2_openlibrary.browsing import (
    BROWSE_CATEGORIES,
    NOT_FICTION,
    NOT_LIFE_STORY,
    NOT_OTHER_GENRES,
    READING_INTERESTS,
    category,
    clause_matches,
    plain_keys,
    reading_interest,
    subcategory,
)


def _query(href: str) -> dict:
    return parse_qs(urlsplit(href).query)


class TestTheDesignsLists:
    def test_seventeen_categories_95_subcategories_and_15_hidden_rows(self):
        assert len(BROWSE_CATEGORIES) == 17
        assert sum(len(c["subcategories"]) for c in BROWSE_CATEGORIES) == 95
        # Fiction's rows are one clause: its 6 subcategories and 2 hidden rows.
        others = [c for c in BROWSE_CATEGORIES if c["code"] != "fiction"]
        assert sum(len(c["sources"]) - len(c["subcategories"]) for c in others) == 13
        assert len(category("fiction")["subcategories"]) == 6
        assert category("fiction")["sources"][0].count("subject_key:") == 8 + 3

    def test_26_interests_in_the_designs_order(self):
        assert [i["presentable_name"] for i in READING_INTERESTS] == [
            "Crime", "True crime", "Thrillers", "Horror", "Romance", "Fantasy", "Fantasy romance",
            "Sci-fi", "Fiction", "Historical fiction", "Adventure", "Classics", "Children’s books",
            "Humor", "Biography", "History", "Philosophy", "Religion", "Arts", "Poetry", "Cooking",
            "Self-help", "Travel", "Business", "Politics", "Science",
        ]

    def test_codes_are_unique_in_their_list(self):
        codes = [c["code"] for c in BROWSE_CATEGORIES]
        assert len(set(codes)) == len(codes)
        codes = [i["code"] for i in READING_INTERESTS]
        assert len(set(codes)) == len(codes)
        for c in BROWSE_CATEGORIES:
            subs = [s["code"] for s in c["subcategories"]]
            assert len(set(subs)) == len(subs), c["code"]

    def test_each_names_the_icon_of_its_own_set(self):
        assert category("fantasy")["icon"] == "browse-fantasy"
        assert reading_interest("fantasy")["icon"] == "interest-fantasy"

    def test_a_category_with_no_subcategories_has_a_row_still(self):
        classics = category("classics")
        assert classics["subcategories"] == []
        assert classics["sources"] == ['subject_key:"classic_literature"']

    def test_humor_is_a_category_of_its_own_with_no_subcategories(self):
        humor = category("humor")
        assert humor["subcategories"] == []
        assert humor["sources"] == ['subject_key:"humor"']
        assert subcategory("arts", "humor") is None

    def test_funny_is_childrens_fiction_that_is_humorous(self):
        assert subcategory("childrens-books", "funny")["sources"] == [
            'subject_key:("children\'s_fiction" AND "humorous_stories")',
        ]

    def test_juvenile_literature_counts_only_on_a_book_not_tagged_fiction(self):
        row = category("childrens-books")["sources"][1]
        assert row == '(subject_key:"juvenile_literature" AND NOT subject_key:"fiction")'
        assert clause_matches(row, {"juvenile_literature"}, set())
        assert not clause_matches(row, {"juvenile_literature", "fiction"}, set())

    def test_the_fiction_key_juvenile_literature_leaves_out_does_not_name_childrens_books(self):
        keys = category("childrens-books")["keys"]
        assert "juvenile_literature" in keys
        assert "fiction" not in keys

    def test_the_bare_history_key_counts_only_on_a_book_without_business_keys(self):
        # Open Library splits "Stocks -- History" into "Stocks" and "History".
        row = category("history")["sources"][0]
        assert row.startswith('((subject_key:"history" AND NOT subject_key:("accounting" OR "american_drama" OR ')
        assert clause_matches(row, {"history", "world_war_1939-1945"}, set())
        # Stocks for the Long Run, The Richest Man in Babylon, Diffusion of Innovations.
        assert not clause_matches(row, {"history", "stocks", "finance", "business"}, set())
        assert not clause_matches(row, {"history", "wealth", "self-help", "success"}, set())
        assert not clause_matches(row, {"history", "innovations", "business__economics__finance"}, set())

    def test_the_business_keys_the_history_row_leaves_out_do_not_name_history(self):
        keys = category("history")["keys"]
        assert "history" in keys
        assert "business" not in keys and "finance" not in keys
        assert "philosophy" not in keys and "biography" not in keys

    def test_the_bare_history_key_counts_only_on_a_book_without_the_keys_of_another_category(self):
        # "Philosophy -- History", "Chemistry -- History": in their own categories.
        row = category("history")["sources"][0]
        assert clause_matches(row, {"history"}, set())
        # Nicomachean Ethics, The Disappearing Spoon, Dream City.
        assert not clause_matches(row, {"history", "philosophy", "ethics"}, set())
        assert not clause_matches(row, {"history", "chemistry"}, set())
        assert not clause_matches(row, {"history", "architecture"}, set())
        # Che, a biography; Maserati, a children's book.
        assert not clause_matches(row, {"history", "biography"}, set())
        assert not clause_matches(row, {"history", "juvenile_literature"}, set())
        # A war memoir is history.
        assert clause_matches(row, {"history", "personal_narratives"}, set())

    def test_history_leaves_out_every_key_of_the_other_non_fiction_categories(self):
        from pyopds2_openlibrary.browsing import _NOT_HISTORY

        for code in ("philosophy-and-religion", "arts", "health-and-self-help", "business", "science-and-learning"):
            # Not "textbooks", which counts only with "Business": a history
            # textbook is a history book.
            assert set(category(code)["keys"]) - {"textbooks"} <= set(_NOT_HISTORY), code

    def test_a_biography_of_the_second_world_war_stays_in_history(self):
        # Het Achterhuis.
        keys = {"biography", "history", "world_war_1939-1945"}
        assert not clause_matches(category("history")["sources"][0], keys, set())
        assert any(clause_matches(s, keys, set()) for s in category("history")["sources"])

    def test_education_leaves_out_bible_study_guides_and_catechisms(self):
        # "Bible -- Study and teaching -- Textbooks".
        row = subcategory("science-and-learning", "education")["sources"][0]
        assert clause_matches(row, {"education", "textbooks", "teaching"}, set())
        assert not clause_matches(row, {"bible", "education", "study_and_teaching", "textbooks"}, set())
        assert not clause_matches(row, {"catholic_church", "education", "religious_education", "textbooks"}, set())
        # The Irish hedge school and its books: about schools, with "Catholic Church".
        assert clause_matches(row, {"catholic_church", "education", "schools", "textbooks"}, set())

    def test_language_and_languages_counts_only_on_a_book_not_tagged_theology(self):
        row = subcategory("science-and-learning", "languages")["sources"][0]
        assert clause_matches(row, {"language_and_languages", "linguistics"}, set())
        # God-talk, Speaking Christian: "Language and languages -- Religious aspects".
        assert not clause_matches(row, {"language_and_languages", "religious_aspects", "theology"}, set())
        assert clause_matches(row, {"foreign_language_study", "theology"}, set())
        assert clause_matches(row, {"english_language", "textbooks"}, set())

    def test_the_keys_education_and_languages_leave_out_do_not_name_the_category(self):
        keys = category("science-and-learning")["keys"]
        assert "language_and_languages" in keys and "foreign_language_study" in keys
        assert "theology" not in keys and "bible" not in keys

    def test_law_leaves_out_cookbooks(self):
        # Joy of Cooking: "Food conservation -- Law".
        row = subcategory("politics-and-law", "law")["sources"][0]
        assert clause_matches(row, {"law", "criminal_law"}, set())
        assert not clause_matches(row, {"law", "cookbook", "cooking", "food_conservation"}, set())
        assert not any(
            clause_matches(s, {"law", "cookbook", "cooking"}, set()) for s in reading_interest("politics")["sources"]
        )

    def test_the_cooking_keys_law_leaves_out_do_not_name_the_category(self):
        keys = category("politics-and-law")["keys"]
        assert "law" in keys
        assert "cooking" not in keys and "cookery" not in keys

    def test_the_politics_chip_is_political_science_alone(self):
        assert subcategory("politics-and-law", "politics")["sources"] == [
            f'(subject_key:"political_science" AND {NOT_FICTION})',
        ]


class TestNonFiction:
    def test_a_non_fiction_row_leaves_out_fiction(self):
        assert subcategory("history", "ancient")["sources"] == [
            f'(subject_key:("ancient_civilization" OR "ancient_history") AND {NOT_FICTION})',
        ]
        assert NOT_FICTION == (
            'NOT subject_key:("children\'s_fiction" OR "fiction" OR "juvenile_fiction"'
            ' OR "love_stories" OR "romance" OR "romance_fiction" OR "romans_nouvelles")'
        )

    def test_every_row_of_a_non_fiction_category_hidden_ones_included(self):
        for code in (
            "biography", "history", "philosophy-and-religion", "health-and-self-help",
            "food-and-lifestyle", "business", "politics-and-law", "science-and-learning",
        ):
            assert all(s.endswith(f" AND {NOT_FICTION})") for s in category(code)["sources"]), code

    def test_theater_is_a_literary_form_and_keeps_fiction(self):
        assert subcategory("arts", "theater")["sources"] == [
            '(subject_key:("plays" OR "theater" OR "english_drama" OR "american_drama")'
            f' OR (subject_key:"drama" AND {NOT_FICTION}))'
        ]
        assert subcategory("arts", "music")["sources"][0].endswith(f" AND {NOT_FICTION})")
        assert category("arts")["sources"][-1] == f'(subject_key:"sculpture" AND {NOT_FICTION})'

    def test_poetry_leaves_out_the_books_tagged_fiction(self):
        [row] = subcategory("arts", "poetry")["sources"]
        assert row == f'(subject_key:"poetry" AND {NOT_FICTION})'
        assert clause_matches(row, {"poetry"}, set())
        assert not clause_matches(row, {"poetry", "fiction"}, set())

    def test_theater_takes_drama_only_from_books_not_tagged_fiction(self):
        [row] = subcategory("arts", "theater")["sources"]
        assert clause_matches(row, {"drama"}, set())
        assert not clause_matches(row, {"drama", "fiction"}, set())
        assert not clause_matches(row, {"drama", "juvenile_fiction"}, set())
        assert clause_matches(row, {"plays", "fiction"}, set())
        assert clause_matches(row, {"english_drama", "fiction"}, set())

    def test_the_fiction_keys_theater_leaves_out_do_not_name_arts(self):
        assert "drama" in category("arts")["keys"]
        assert "fiction" not in category("arts")["keys"]

    def test_fiction_categories_and_humor_keep_fiction(self):
        for code in ("crime-and-thrillers", "romance", "fantasy", "sci-fi", "fiction", "classics", "childrens-books", "humor"):
            assert not any(NOT_FICTION in s for s in category(code)["sources"]), code

    def test_NOT_LIFE_STORY(self):
        assert NOT_LIFE_STORY == 'NOT subject_key:("personal_narratives" OR "autobiography" OR "true_crime")'

    def test_a_true_crime_book_is_not_a_romance(self):
        # In Cold Blood has "Romance" from one of its editions.
        keys = {"fiction", "murder", "romance", "true_crime"}
        assert not any(clause_matches(s, keys, set()) for s in category("romance")["sources"])
        assert any(clause_matches(s, keys, set()) for s in category("crime-and-thrillers")["sources"])

    def test_every_row_of_a_fiction_genre_leaves_out_the_life_stories_but_true_crime(self):
        for code in ("crime-and-thrillers", "romance", "fantasy", "sci-fi"):
            for s in category(code)["sources"]:
                if s == 'subject_key:"true_crime"':
                    continue
                assert s.endswith(f" AND {NOT_LIFE_STORY})"), (code, s)
        assert category("fiction")["sources"][0].endswith(f" AND {NOT_LIFE_STORY} AND {NOT_OTHER_GENRES})")
        assert subcategory("crime-and-thrillers", "true-crime")["sources"] == ['subject_key:"true_crime"']
        assert subcategory("fiction", "adventure")["sources"][0].endswith(f" AND {NOT_LIFE_STORY} AND {NOT_OTHER_GENRES})")

    def test_classics_childrens_books_humor_and_non_fiction_keep_the_life_stories(self):
        for c in BROWSE_CATEGORIES:
            if c["code"] in ("crime-and-thrillers", "romance", "fantasy", "sci-fi", "fiction"):
                continue
            assert not any(NOT_LIFE_STORY in s for s in c["sources"]), c["code"]

    def test_the_life_story_keys_a_row_leaves_out_do_not_name_the_category(self):
        assert "autobiography" not in category("fantasy")["keys"]
        assert "personal_narratives" not in category("fiction")["keys"]

    def test_an_interest_of_a_non_fiction_category_leaves_out_fiction_too(self):
        assert all(NOT_FICTION in s for s in reading_interest("science")["sources"])
        arts = reading_interest("arts")["sources"]
        # All but Theater.
        assert sum(s.endswith(f" AND {NOT_FICTION})") for s in arts) == len(arts) - 1

    def test_the_fiction_keys_a_row_leaves_out_do_not_name_the_category(self):
        assert "fiction" not in category("history")["keys"]
        assert "juvenile_fiction" not in category("science-and-learning")["keys"]

    def test_the_whole_query_still_takes_the_readers_languages(self):
        with patch.object(openlibrary, "fetch_languages_map", return_value={"eng": "en", "fre": "fr"}):
            query = openlibrary.genre_author_query(category("history"), "en,fr")
        assert query.startswith('(((subject_key:"history" AND NOT subject_key:("accounting" OR "american_drama" OR ')
        assert f'"theology")) AND {NOT_FICTION}) OR ' in query
        assert query.endswith(" language:(eng OR fre)")


class TestInterests:
    def test_an_interest_is_addressed_by_its_own_code(self):
        # Not by its category's codes: its page has no subcategories to
        # choose from, as a category's has.
        assert reading_interest("crime")["address"] == {"interest": "crime"}
        assert reading_interest("romance")["address"] == {"interest": "romance"}

    def test_an_interest_is_one_subcategory(self):
        interest = reading_interest("historical-fiction")
        assert interest["target"] == {"category": "fiction", "subcategory": "historical"}
        assert interest["sources"] == subcategory("fiction", "historical")["sources"]

    def test_an_interest_is_one_whole_category(self):
        interest = reading_interest("fantasy")
        assert interest["target"] == {"category": "fantasy"}
        # The hidden row and Fantasy romance's are in it too.
        assert interest["sources"] == category("fantasy")["sources"]
        assert f'(subject_key:"fiction_romance_fantasy" AND {NOT_LIFE_STORY})' in interest["sources"]

    def test_new_and_renamed_interests(self):
        assert reading_interest("humor")["target"] == {"category": "humor"}
        assert reading_interest("humor")["icon"] == "interest-humor"
        assert reading_interest("arts")["target"] == {"category": "arts"}
        assert reading_interest("adventure")["target"] == {"category": "fiction", "subcategory": "adventure"}
        assert reading_interest("arts-and-culture") is None
        assert reading_interest("action-and-adventure") is None

    def test_politics_is_all_of_politics_and_law(self):
        assert reading_interest("politics")["target"] == {"category": "politics-and-law"}

    def test_science_is_the_science_chip_not_education_or_languages(self):
        assert reading_interest("science")["target"] == {"category": "science-and-learning", "subcategory": "science"}


class TestQueries:
    def test_a_category_is_any_of_its_rows_hidden_ones_included(self):
        query = openlibrary.genre_query(category("romance"))
        assert query.startswith(
            '(((subject_key:("fiction_romance_general" OR "love_stories" OR "romance_fiction")'
            ' OR (subject_key:"romance" AND NOT subject_key:("classic_literature" OR "juvenile_fiction")))'
            f' AND {NOT_LIFE_STORY}) OR '
        )
        assert f'(subject_key:"fiction_romance_paranormal_general" AND {NOT_LIFE_STORY}))' in query
        assert query.endswith(' -subject:"content_warning:cover" ebook_access:[borrowable TO *]')

    def test_a_row_keeps_its_conditions(self):
        query = openlibrary.genre_query(subcategory("biography", "women"))
        assert query.startswith(f'(subject_key:("biography" AND "women") AND {NOT_FICTION}) ')

    def test_the_plain_keys_leave_out_a_key_that_counts_only_with_another(self):
        assert plain_keys('subject_key:("biography" AND "history")') == []
        assert plain_keys('(subject_key:"mathematics" OR subject_key:("algebra" AND "textbooks"))') == ["mathematics"]
        assert plain_keys('subject_key:("a" OR "b")') == ["a", "b"]

    def test_the_plain_keys_leave_out_a_key_after_not(self):
        assert plain_keys(f'(subject_key:"drama" AND {NOT_FICTION})') == ["drama"]
        assert plain_keys(f'(subject_key:"short_stories" AND {NOT_OTHER_GENRES})') == ["short_stories"]

    def test_a_category_query_fits_in_an_address_open_library_takes(self):
        # Open Library answers 414 past 8 KB.
        from urllib.parse import quote_plus

        for c in BROWSE_CATEGORIES:
            for target in [c] + c["subcategories"]:
                assert len(quote_plus(openlibrary.genre_query(target))) < 6000, target["presentable_name"]


class TestFictionGenres:
    def test_fiction_leaves_out_the_other_fiction_genres_and_childrens_books(self):
        whole = category("fiction")["sources"][0]
        literary = subcategory("fiction", "literary")["sources"][0]
        for row in (whole, literary):
            assert clause_matches(row, {"fiction", "literary_fiction"}, set())
            # Sleeping Murder, Ringworld, Anansi Boys, The Lucky One, Flipped.
            for genre in ("detective_and_mystery_stories", "science_fiction", "fantasy", "love_stories", "juvenile_fiction"):
                assert not clause_matches(row, {"fiction", "literary_fiction", genre}, set()), genre

    def test_fiction_keeps_a_classic_with_a_wrong_genre_key(self):
        # Of Mice and Men has "Juvenile fiction", Heart of Darkness "Romance".
        row = subcategory("fiction", "historical")["sources"][0]
        assert clause_matches(row, {"fiction", "historical_fiction", "juvenile_fiction", "classic_literature"}, set())
        assert clause_matches(category("fiction")["sources"][0], {"fiction", "romance", "classic_literature"}, set())

    def test_fiction_keeps_a_popular_novel_with_juvenile_literature(self):
        # Gravity's Rainbow.
        assert clause_matches(category("fiction")["sources"][0], {"fiction", "juvenile_literature"}, set())

    def test_the_genre_keys_fiction_leaves_out_do_not_name_it(self):
        assert "fantasy" not in category("fiction")["keys"]
        assert "juvenile_fiction" not in category("fiction")["keys"]

    def test_romance_takes_the_bare_romance_key_only_on_an_adult_novel_not_a_classic(self):
        [row] = [s for s in category("romance")["sources"] if '"romance"' in s]
        # Fifty Shades Freed.
        assert clause_matches(row, {"fiction", "romance"}, set())
        # Heart of Darkness, Divergent.
        assert not clause_matches(row, {"fiction", "romance", "classic_literature"}, set())
        assert not clause_matches(row, {"fiction", "romance", "juvenile_fiction"}, set())
        # The Age of Innocence is a love story.
        assert clause_matches(row, {"fiction", "love_stories", "romance", "classic_literature"}, set())

    def test_a_fantasy_novel_with_a_general_science_fiction_key_is_not_sci_fi(self):
        sci_fi, fantasy = category("sci-fi")["sources"], category("fantasy")["sources"]
        # The Amber Spyglass, Small Gods.
        keys = {"fiction", "fantasy", "fantasy_fiction", "science_fiction"}
        assert not any(clause_matches(s, keys, set()) for s in sci_fi)
        assert any(clause_matches(s, keys, set()) for s in fantasy)
        # Ringworld.
        assert any(clause_matches(s, {"fiction", "science_fiction"}, set()) for s in sci_fi)

    def test_a_science_fiction_novel_with_a_general_fantasy_key_is_not_fantasy(self):
        sci_fi, fantasy = category("sci-fi")["sources"], category("fantasy")["sources"]
        # The War of the Worlds, The Hitchhiker's Guide.
        keys = {"fiction", "fiction_fantasy_general", "fiction_science_fiction_general", "science_fiction"}
        assert not any(clause_matches(s, keys, set()) for s in fantasy)
        assert any(clause_matches(s, keys, set()) for s in sci_fi)
        # An epic fantasy with a science fiction key stays: The Eye of the World.
        keys = {"fantasy", "fiction_fantasy_epic", "fiction_science_fiction_general"}
        assert any(clause_matches(s, keys, set()) for s in fantasy)


class TestBrowseTarget:
    def test_a_category_or_one_of_its_subcategories(self):
        assert openlibrary.browse_target("fantasy")["presentable_name"] == "Fantasy"
        assert openlibrary.browse_target("fantasy", "epic")["presentable_name"] == "Epic"

    def test_a_code_it_does_not_have_is_none(self):
        assert openlibrary.browse_target("westerns") is None
        assert openlibrary.browse_target("fantasy", "westerns") is None


class TestCategoryNavigation:
    def test_all_then_the_subcategories_the_one_shown_marked_self(self):
        nav = openlibrary.category_navigation("https://x/search", "sci-fi", "space-opera", sort="trending")
        assert [n.title for n in nav] == ["All", "Space opera", "Hard sci-fi"]
        assert [n.rel for n in nav] == [openlibrary.REL_ALL, "self", None]
        assert _query(nav[0].href) == {"sort": ["trending"], "category": ["sci-fi"]}
        assert _query(nav[2].href) == {"sort": ["trending"], "category": ["sci-fi"], "subcategory": ["hard-sci-fi"]}

    def test_all_is_self_on_the_category(self):
        nav = openlibrary.category_navigation("https://x/search", "sci-fi")
        assert nav[0].rel == ["self", openlibrary.REL_ALL]
        assert all(n.rel is None for n in nav[1:])

    def test_all_says_what_it_is(self):
        assert openlibrary.REL_ALL == "https://openlibrary.org/opds/rel/all"

    def test_each_keeps_the_pages_order_filter_and_languages(self):
        nav = openlibrary.category_navigation(
            "https://x/search", "sci-fi", sort="new", mode="ebooks", language="en,fr",
            media_type="audiobook", access="print_disabled",
        )
        assert _query(nav[1].href) == {
            "sort": ["new"], "category": ["sci-fi"], "subcategory": ["space-opera"], "mode": ["ebooks"],
            "language": ["en,fr"], "media_type": ["audiobook"], "access": ["print_disabled"],
        }

    def test_none_for_a_category_with_no_subcategories_or_none_at_all(self):
        assert openlibrary.category_navigation("https://x/search", "classics") == []
        assert openlibrary.category_navigation("https://x/search", "westerns") == []


class TestFacetsOfACategory:
    def test_every_link_keeps_the_category_and_not_the_query(self):
        facets = OpenLibraryDataProvider.build_facets(
            base_url="https://x", query="ignored", sort="trending", title="Fantasy",
            address={"category": "fantasy", "subcategory": "epic"},
        )
        for group in facets:
            for link in group["links"]:
                query = _query(link["href"])
                assert query["category"] == ["fantasy"]
                assert query["subcategory"] == ["epic"]
                assert "query" not in query and "title" not in query
        # A category is opened in an order, so it offers Sort.
        assert facets[-1]["metadata"]["title"] == "Sort"


class TestInterestNavigation:
    def test_an_interest_on_the_front_page(self):
        nav = openlibrary.interest_navigation("https://x/search", reading_interest("true-crime"), language="en")
        assert nav.rel == openlibrary.REL_READING_INTEREST
        assert nav.title == "True crime"
        assert nav.properties == {"code": "true-crime", "icon": "interest-true-crime"}
        assert _query(nav.href) == {
            "sort": ["trending"], "interest": ["true-crime"], "language": ["en"],
        }
