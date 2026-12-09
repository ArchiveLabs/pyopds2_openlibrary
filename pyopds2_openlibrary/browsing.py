"""The browsing categories and the reading interests: what the front page
lists to browse, what a category's page offers as its subcategories, and
what a new reader is asked to pick.

The source is the design's "Open books browsing and reading interests" of
24 November 2026: 17 categories, 95 visible subcategories and 15 hidden
source rows, and 26 interests. A category's books are all its rows together
(OR), the hidden ones included; a subcategory's are its own row; an
interest's are the one category or the one subcategory it names.

Each row is a complete Solr clause as the design gives it, conditions and
all (``subject_key:("biography" AND "history")``): it is never taken apart,
only joined to the others with OR. In a non-fiction category, each row
also leaves out the books tagged as fiction (``NOT_FICTION``), except the
row of a literary form (Theater under Arts). In a fiction
genre, each row leaves out the life stories (``NOT_LIFE_STORY``), except
True crime. In Fiction, each row also leaves out the books of the other
fiction genres and the children's books (``NOT_OTHER_GENRES``), except the
classics. The availability and language filters are added after, to the
whole, by the code that searches.
"""

from __future__ import annotations

import re
from typing import Optional

# One row of a category: the code and label of the subcategory it is, or
# None for a hidden row, which only adds to the category's own books.
_Row = tuple[Optional[str], Optional[str], str]

# What a non-fiction row leaves out. Open Library splits a heading such as
# "Spain -- Politics and government -- Fiction" into separate subjects, so a
# novel carries the subjects of a non-fiction category too. The romance keys
# count as fiction: a romance novel often has no "fiction" key.
NOT_FICTION = (
    'NOT subject_key:("children\'s_fiction" OR "fiction" OR "juvenile_fiction"'
    ' OR "love_stories" OR "romance" OR "romance_fiction" OR "romans_nouvelles")'
)

# The categories whose rows leave out fiction, and in them the rows of a
# literary form, which do not. Poetry is not one: novels carry "poetry"
# from some of their editions (Robinson Crusoe, Rasselas), so the row
# leaves out fiction. Some epics tagged as fiction (the Aeneid) go out too.
_NON_FICTION = {
    "biography", "history", "philosophy-and-religion", "arts", "health-and-self-help",
    "food-and-lifestyle", "business", "politics-and-law", "science-and-learning",
}
_LITERARY_FORMS = {("arts", "theater")}

# What a row of a fiction genre leaves out. A popular work has the subjects
# of all its editions, the wrong ones too: La Nuit has "Fiction, fantasy,
# general", The Glass Castle a science fiction key, and In Cold Blood
# "Romance".
NOT_LIFE_STORY = 'NOT subject_key:("personal_narratives" OR "autobiography" OR "true_crime")'

# The fiction genres whose rows leave out the life stories, and in them the
# rows that do not.
_FICTION_GENRES = {"crime-and-thrillers", "romance", "fantasy", "sci-fi", "fiction"}
_TRUE_STORIES = {("crime-and-thrillers", "true-crime")}


# The keys that make the bare history key a "Business -- History",
# "Philosophy -- History" or "Science -- History" heading, not a history
# book (Stocks for the Long Run, Nicomachean Ethics, The Disappearing
# Spoon): the keys of Business, Philosophy and religion, Arts, Health and
# self-help, and Science and learning. Also the keys of a biography (Che,
# Autobiography of Malcolm X) and of a children's book (Maserati, Full
# Throttle), which have categories of their own.
_NOT_HISTORY = (
    "accounting", "american_drama", "architecture", "art", "art__art_instruction", "astronomy",
    "autobiography", "biographies", "biography", "biography__autobiography", "biology", "buddhism",
    "business", "business__economics", "business__economics__finance", "chemistry", "christianity",
    "commerce", "computer_science", "dance", "design", "drama", "drawing", "ecology", "economics",
    "engineering", "english_drama", "entrepreneurship", "ethics", "exercise", "fashion", "film",
    "finance", "foreign_language_study", "geology", "graphic_design", "health", "hinduism",
    "history_of_art__art__design_styles", "investments", "islam", "judaism", "juvenile_literature",
    "juvenile_nonfiction", "language_and_languages", "linguistics", "logic", "management",
    "marketing", "mathematics", "medicine", "mental_health", "motion_pictures", "music",
    "music_theory", "natural_history", "nutrition", "painting__paintings", "parenting",
    "personal_finance", "philosophy", "photography", "physical_fitness", "physics", "plays",
    "poetry", "programming", "psychology", "religion", "sculpture", "self-help",
    "self-help_techniques", "spirituality", "success", "success_in_business", "technology",
    "theater", "theology",
)

# The fantasy and the science fiction keys. Open Library splits "Fantasy and
# science fiction" into both, so a fantasy novel carries a general science
# fiction key (The Amber Spyglass, Small Gods), and a science fiction novel
# a general fantasy key (The War of the Worlds). In Sci-fi, the general keys
# count only on a book without a fantasy key. In Fantasy, the general keys
# count only on a book without a specific science fiction key. So a book
# with only the general keys of both is in Fantasy.
_FANTASY = (
    "fantasy", "fantasy_fiction", "fiction_fantasy_epic", "fiction_fantasy_general",
    "fiction_fantasy_historical", "fiction_fantasy_urban", "fiction_romance_fantasy",
)
_SCIENCE_FICTION = (
    "fiction_science_fiction_action__adventure", "fiction_science_fiction_general",
    "fiction_science_fiction_hard_science_fiction", "fiction_science_fiction_space_opera",
    "hard_science_fiction",
)

# The keys of a Bible study guide or a catechism, which Open Library also
# tags "Education" and "Textbooks" ("Bible -- Study and teaching --
# Textbooks"): not a book about education.
_NOT_EDUCATION = (
    "bible", "catechetics", "christian_education", "christian_education_of_adults",
    "christian_education_of_children", "christian_education_of_young_people", "church_music",
    "jewish_religious_education", "religions", "religious_education", "theology",
)

# The keys of a cookbook: the Cooking row's. Open Library splits "Food
# conservation -- Law" into two subjects, so a cookbook carries the bare law
# key (Joy of Cooking).
_COOKING = ("cookbooks", "cookery", "cooking", "recipes")


def _key(*keys: str) -> str:
    """``subject_key:"a"`` for one key, ``subject_key:("a" OR "b")`` for more."""
    quoted = [f'"{k}"' for k in keys]
    return f"subject_key:{quoted[0]}" if len(quoted) == 1 else f'subject_key:({" OR ".join(quoted)})'


def _all(*keys: str) -> str:
    """``subject_key:("a" AND "b")``: a book with every one of the keys."""
    return f'subject_key:({" AND ".join(f"{chr(34)}{k}{chr(34)}" for k in keys)})'


# (code, name, rows), in the order the front page lists them.
_CATEGORIES: list[tuple[str, str, list[_Row]]] = [
    ("crime-and-thrillers", "Crime and thrillers", [
        ("crime", "Crime", _key("crime_fiction", "detective_and_mystery_stories", "fiction_mystery__detective_police_procedural")),
        ("police-procedurals", "Police procedurals", _key("fiction_mystery__detective_police_procedural")),
        ("true-crime", "True crime", _key("true_crime")),
        ("thrillers", "Thrillers", _key("suspense_fiction", "thriller")),
        ("horror", "Horror", _key("horror", "horror_tales")),
    ]),
    ("romance", "Romance", [
        # The bare romance key is also the old name of any novel (Heart of
        # Darkness), and YA editions carry it (Divergent): it counts only
        # on a book not tagged as a classic or as juvenile fiction.
        (None, None,
            f'({_key("fiction_romance_general", "love_stories", "romance_fiction")}'
            f' OR ({_key("romance")} AND NOT {_key("classic_literature", "juvenile_fiction")}))'),
        ("contemporary", "Contemporary", _key("fiction_romance_contemporary")),
        ("historical", "Historical", _key("fiction_romance_historical_general")),
        ("suspense", "Suspense", _key("fiction_romance_suspense")),
        ("paranormal", "Paranormal", _key("fiction_romance_paranormal_general")),
    ]),
    ("fantasy", "Fantasy", [
        (None, None,
            f'({_key("fiction_fantasy_epic", "fiction_fantasy_historical", "fiction_fantasy_urban", "fiction_romance_fantasy")}'
            f' OR ({_key("fantasy", "fantasy_fiction", "fiction_fantasy_general")} AND NOT {_key(*_SCIENCE_FICTION)}))'),
        ("epic", "Epic", _key("fiction_fantasy_epic")),
        ("urban", "Urban", _key("fiction_fantasy_urban")),
        ("historical", "Historical", _key("fiction_fantasy_historical")),
        ("romance", "Romance", _key("fiction_romance_fantasy")),
    ]),
    ("sci-fi", "Sci-fi", [
        (None, None,
            f'({_key(*_SCIENCE_FICTION)}'
            f' OR ({_key("science-fiction", "science_fiction")} AND NOT {_key(*_FANTASY)}))'),
        ("space-opera", "Space opera", _key("fiction_science_fiction_space_opera")),
        ("hard-sci-fi", "Hard sci-fi", _key("fiction_science_fiction_hard_science_fiction", "hard_science_fiction")),
    ]),
    ("fiction", "Fiction", [
        (None, None, _key("fiction", "fiction_general")),
        ("literary", "Literary", _key("general__literary_fiction", "literary_fiction")),
        ("historical", "Historical", _key("historical_fiction")),
        ("short-stories", "Short stories", _key("short_stories")),
        ("adventure", "Adventure", _key("action__adventure", "adventure", "adventure_stories", "fiction_action__adventure")),
        ("westerns", "Westerns", _key("fiction_westerns")),
        (None, None, _key("fiction_psychological")),
        ("war", "War", _key("fiction_war__military")),
    ]),
    ("classics", "Classics", [
        (None, None, _key("classic_literature")),
    ]),
    ("childrens-books", "Children’s books", [
        ("stories", "Stories", _key("children's_fiction", "children's_stories", "juvenile_fiction")),
        # Popular novels carry "Juvenile literature" from some of their
        # editions (Gravity's Rainbow): the key counts only on a book not
        # tagged as fiction. Children's fiction comes in by Stories.
        (None, None, f'({_key("juvenile_literature")} AND NOT {_key("fiction")})'),
        ("poetry", "Poetry", _key("children's_poetry", "juvenile_poetry", "stories_in_rhyme")),
        ("bedtime", "Bedtime", _key("bedtime")),
        ("picture-books", "Picture books", _key("picture_books")),
        ("nonfiction", "Nonfiction", _key("juvenile_nonfiction")),
        ("funny", "Funny", _all("children's_fiction", "humorous_stories")),
    ]),
    ("humor", "Humor", [
        (None, None, _key("humor")),
    ]),
    ("biography", "Biography", [
        (None, None, _key("biographies", "biography", "biography__autobiography")),
        ("memoirs", "Memoirs", _key("autobiography", "autobiography_and_memoir", "memoirs", "personal_memoirs", "personal_narratives")),
        ("historical", "Historical", _all("biography", "history")),
        ("politics", "Politics", _all("biography", "politics_and_government")),
        ("world-war-ii", "World War II", _all("biography", "world_war_1939-1945")),
        ("women", "Women", _all("biography", "women")),
        ("artists", "Artists", _all("artists", "biography")),
    ]),
    ("history", "History", [
        # Open Library splits "Stocks -- History" into "Stocks" and "History",
        # so a business or a philosophy book carries the bare history key:
        # the key counts only on a book without the keys of the other
        # non-fiction categories (_NOT_HISTORY). A book about the history of
        # a business topic is in Business. A biography of the Second World
        # War stays, by World War II.
        (None, None, f'({_key("history")} AND NOT {_key(*_NOT_HISTORY)})'),
        ("ancient", "Ancient", _key("ancient_civilization", "ancient_history")),
        ("archaeology", "Archaeology", _key("antiquities", "archaeology")),
        ("world-war-ii", "World War II",
            f'({_all("biography", "world_war_1939-1945")} OR {_all("history", "world_war_1939-1945")})'),
        ("world-history", "World history", _key("world_history")),
        ("modern", "Modern", _key("modern_history")),
        ("military", "Military", _key("military_history")),
        (None, None, _key("social_history")),
        ("world-war-i", "World War I", _key("world_war_1914-1918")),
    ]),
    ("philosophy-and-religion", "Philosophy and religion", [
        ("philosophy", "Philosophy", _key("ethics", "logic", "philosophy")),
        ("ethics", "Ethics", _key("ethics")),
        ("religion", "Religion", _key(
            "buddhism", "christianity", "hinduism", "islam", "judaism", "religion", "spirituality", "theology",
        )),
        ("christianity", "Christianity", _key("christianity")),
        ("islam", "Islam", _key("islam")),
        ("judaism", "Judaism", _key("judaism")),
        ("buddhism", "Buddhism", _key("buddhism")),
        ("hinduism", "Hinduism", _key("hinduism")),
        ("spirituality", "Spirituality", _key("spirituality")),
    ]),
    ("arts", "Arts", [
        ("architecture", "Architecture", _key("architecture")),
        ("art", "Art", _key("art", "art__art_instruction")),
        ("art-history", "Art history", _key("history_of_art__art__design_styles")),
        ("dance", "Dance", _key("dance")),
        ("design", "Design", _key("design", "graphic_design")),
        ("fashion", "Fashion", _key("fashion")),
        ("film", "Film", _key("film", "motion_pictures")),
        ("music", "Music", _key("music", "music_theory")),
        ("drawing-and-painting", "Drawing and painting", _key("drawing", "painting__paintings")),
        ("photography", "Photography", _key("photography")),
        # Novels carry "drama" too (Harry Potter, Dracula): it counts only
        # on a book not tagged as fiction. The negation is "X AND NOT Y":
        # Solr reads a bracketed "(NOT Y)" alone in another way.
        ("theater", "Theater",
            f'({_key("plays", "theater", "english_drama", "american_drama")}'
            f' OR ({_key("drama")} AND {NOT_FICTION}))'),
        ("poetry", "Poetry", _key("poetry")),
        (None, None, _key("sculpture")),
    ]),
    ("health-and-self-help", "Health and self-help", [
        ("self-help", "Self-help", _key("mental_health", "self-help", "self-help_techniques")),
        ("mental-health", "Mental health", _key("mental_health")),
        ("health", "Health", _key("health")),
        ("nutrition", "Nutrition", _key("nutrition")),
        ("fitness", "Fitness", _key("exercise", "physical_fitness")),
        ("parenting", "Parenting", _key("parenting")),
    ]),
    ("food-and-lifestyle", "Food and lifestyle", [
        ("cooking", "Cooking", _key(*_COOKING)),
        ("travel", "Travel", _key("description_and_travel", "travel")),
        ("hobbies", "Hobbies", _key("handicraft", "hobbies")),
        ("gardening", "Gardening", _key("gardening")),
        ("sports", "Sports", _key("sports")),
    ]),
    ("business", "Business", [
        ("management", "Management", _key("management")),
        ("entrepreneurship", "Entrepreneurship", _key("entrepreneurship")),
        ("economics", "Economics", _key("business__economics", "economics")),
        ("success", "Success", _key("success_in_business")),
        ("finance", "Finance", _key("finance")),
        (None, None,
            f'({_key("accounting", "business", "business__economics", "commerce", "economics", "entrepreneurship", "finance", "management", "marketing", "success_in_business")}'
            f' OR (subject:"Business" AND subject_key:"textbooks"))'),
        ("marketing", "Marketing", _key("marketing")),
    ]),
    ("politics-and-law", "Politics and law", [
        ("politics", "Politics", _key("political_science")),
        # A cookbook carries the bare law key too: the key counts only on a
        # book without the cooking keys.
        ("law", "Law", f'({_key("law")} AND NOT {_key(*_COOKING)})'),
        ("foreign-affairs", "Foreign affairs", _key("international_relations")),
        (None, None, _key("economic_policy")),
    ]),
    ("science-and-learning", "Science and learning", [
        ("biology", "Biology", _key("biology")),
        ("chemistry", "Chemistry", _key("chemistry")),
        ("mathematics", "Mathematics", f'(subject_key:"mathematics" OR {_all("algebra", "textbooks")})'),
        ("physics", "Physics", _key("physics")),
        ("computing", "Computing", _key("computer_science", "programming")),
        ("psychology", "Psychology", _key("psychology")),
        ("science", "Science",
            f'({_key("astronomy", "biology", "chemistry", "computer_science", "ecology", "engineering", "geology", "mathematics", "medicine", "natural_history", "physics", "programming", "psychology", "technology")}'
            f' OR {_all("algebra", "textbooks")} OR {_all("geography", "textbooks")} OR {_all("science", "textbooks")})'),
        ("medicine", "Medicine", _key("medicine")),
        ("technology", "Technology", _key("engineering", "technology")),
        ("astronomy", "Astronomy", _key("astronomy")),
        ("ecology", "Ecology", _key("ecology")),
        ("nature", "Nature", _key("natural_history")),
        # Bible study guides and catechisms carry "education" and
        # "textbooks" too: the row leaves out the books with their keys.
        ("education", "Education", f'({_all("education", "textbooks")} AND NOT {_key(*_NOT_EDUCATION)})'),
        # "Language and languages -- Religious aspects" puts theology books
        # (God-talk, Speaking Christian) in Languages: the key counts only
        # on a book not tagged as theology.
        ("languages", "Languages",
            f'({_key("foreign_language_study")} OR ({_key("language_and_languages")} AND NOT {_key("theology")})'
            f' OR {_all("english_language", "textbooks")})'),
        (None, None, _key("linguistics")),
    ]),
]

# (code, name, category, subcategory or None for the whole category), in the
# order the onboarding lists them: related interests together, not by
# popularity.
_INTERESTS: list[tuple[str, str, str, Optional[str]]] = [
    ("crime", "Crime", "crime-and-thrillers", "crime"),
    ("true-crime", "True crime", "crime-and-thrillers", "true-crime"),
    ("thrillers", "Thrillers", "crime-and-thrillers", "thrillers"),
    ("horror", "Horror", "crime-and-thrillers", "horror"),
    ("romance", "Romance", "romance", None),
    ("fantasy", "Fantasy", "fantasy", None),
    ("fantasy-romance", "Fantasy romance", "fantasy", "romance"),
    ("sci-fi", "Sci-fi", "sci-fi", None),
    ("fiction", "Fiction", "fiction", None),
    ("historical-fiction", "Historical fiction", "fiction", "historical"),
    ("adventure", "Adventure", "fiction", "adventure"),
    ("classics", "Classics", "classics", None),
    ("childrens-books", "Children’s books", "childrens-books", None),
    ("humor", "Humor", "humor", None),
    ("biography", "Biography", "biography", None),
    ("history", "History", "history", None),
    ("philosophy", "Philosophy", "philosophy-and-religion", "philosophy"),
    ("religion", "Religion", "philosophy-and-religion", "religion"),
    ("arts", "Arts", "arts", None),
    ("poetry", "Poetry", "arts", "poetry"),
    ("cooking", "Cooking", "food-and-lifestyle", "cooking"),
    ("self-help", "Self-help", "health-and-self-help", "self-help"),
    ("travel", "Travel", "food-and-lifestyle", "travel"),
    ("business", "Business", "business", None),
    ("politics", "Politics", "politics-and-law", None),
    ("science", "Science", "science-and-learning", "science"),
]


_PLAIN_KEYS = re.compile(r'(?<!NOT )(?<!NOT \()subject_key:(\((?:"[^"]*"(?: OR )?)+\)|"[^"]*")')


def plain_keys(clause: str) -> list[str]:
    """The subject keys a clause takes alone, any one of them enough: those of
    its ``subject_key:"a"`` and ``subject_key:("a" OR "b")`` parts. A key
    that only counts with another (``("biography" AND "history")``) is not
    one: history alone is not a biography. Nor is a key the clause leaves
    out (``NOT subject_key:"fiction"``, ``NOT (subject_key:"fantasy" AND
    ...)``)."""
    keys: list[str] = []
    for group in _PLAIN_KEYS.findall(clause):
        keys += re.findall(r'"([^"]*)"', group)
    return keys


# The categories whose books Fiction leaves out: a crime novel, a fantasy
# novel or a children's story is in its own category, not in Fiction too.
_OTHER_GENRES = ("crime-and-thrillers", "romance", "fantasy", "sci-fi", "childrens-books")

# What a row of Fiction leaves out: a book with a key of the other genres'
# rows, except a classic. A classic often has a wrong genre key from one of
# its editions ("Romance" on Heart of Darkness, "Juvenile fiction" on Of
# Mice and Men). Not "juvenile_literature": popular novels carry it, and
# Children's books takes it only on a book not tagged as fiction.
NOT_OTHER_GENRES = (
    "NOT ("
    + _key(*dict.fromkeys(
        k
        for code, _, rows in _CATEGORIES if code in _OTHER_GENRES
        for _, _, q in rows
        for k in plain_keys(q)
        if k != "juvenile_literature"
    ))
    + f' AND NOT {_key("classic_literature")})'
)


def _source(category_code: str, sub: Optional[str], row: str) -> str:
    """The clause a row searches: the row itself, in a non-fiction category
    the row without the books tagged as fiction, and in a fiction genre the
    row without the life stories. In Fiction, also without the books of the
    other fiction genres."""
    if category_code in _NON_FICTION and (category_code, sub) not in _LITERARY_FORMS:
        return f"({row} AND {NOT_FICTION})"
    if category_code == "fiction":
        return f"({row} AND {NOT_LIFE_STORY} AND {NOT_OTHER_GENRES})"
    if category_code in _FICTION_GENRES and (category_code, sub) not in _TRUE_STORIES:
        return f"({row} AND {NOT_LIFE_STORY})"
    return row


def _category(code: str, name: str, rows: list[_Row]) -> dict:
    # The keys come from the rows as the design gives them: the fiction
    # keys a row leaves out do not name the category.
    keys = list(dict.fromkeys(k for _, _, q in rows for k in plain_keys(q)))
    # Fiction's rows all leave out the same long list of keys: its own
    # books are its rows together with the list once, else the search's
    # address is too long for Open Library (414 past 8 KB).
    if code == "fiction":
        sources = [_source(code, None, f'({" OR ".join(q for _, _, q in rows)})')]
    else:
        sources = [_source(code, sub, q) for sub, _, q in rows]
    return {
        "code": code,
        "presentable_name": name,
        "icon": f"browse-{code}",
        "sources": sources,
        "keys": keys,
        "address": {"category": code},
        "subcategories": [
            {
                "code": sub,
                "presentable_name": label,
                "sources": [_source(code, sub, q)],
                "address": {"category": code, "subcategory": sub},
            }
            for sub, label, q in rows
            if sub is not None
        ],
    }


BROWSE_CATEGORIES: list[dict] = [_category(*c) for c in _CATEGORIES]


def category(code: Optional[str]) -> Optional[dict]:
    """The browsing category named by ``code``, or None."""
    return next((c for c in BROWSE_CATEGORIES if c["code"] == code), None)


def subcategory(category_code: Optional[str], code: Optional[str]) -> Optional[dict]:
    """The subcategory ``code`` of the category ``category_code``, or None."""
    found = category(category_code)
    if found is None:
        return None
    return next((s for s in found["subcategories"] if s["code"] == code), None)


def _interest(code: str, name: str, category_code: str, sub: Optional[str]) -> dict:
    target = subcategory(category_code, sub) if sub else category(category_code)
    assert target is not None, f"the interest {code} names no {category_code}/{sub}"
    return {
        "code": code,
        "presentable_name": name,
        "icon": f"interest-{code}",
        "sources": list(target["sources"]),
        # Its own address, not its category's: an interest's page is its
        # books alone, with no All and no subcategories to choose from.
        "address": {"interest": code},
        # The category or subcategory it is, by its codes.
        "target": dict(target["address"]),
    }


READING_INTERESTS: list[dict] = [_interest(*i) for i in _INTERESTS]


def reading_interest(code: Optional[str]) -> Optional[dict]:
    """The reading interest named by ``code``, or None."""
    return next((i for i in READING_INTERESTS if i["code"] == code), None)


# The characters Open Library drops when it makes a subject's key from its
# name (``normalize_subject_name`` in openlibrary/utils): what the rows'
# ``subject_key`` clauses are matched against.
_SUBJECT_CHARS_TO_DROP = frozenset(""";/?:@&=+$,<>#%"{}|\\^[]`\n\r""")


def subject_key(name: str) -> str:
    """The key Open Library gives a subject: ``"Fiction, romance, fantasy"``
    is ``fiction_romance_fantasy``."""
    return "".join("_" if c == " " else c for c in name.strip().lower() if c not in _SUBJECT_CHARS_TO_DROP)


_TOKEN = re.compile(r'\s*(\(|\)|"[^"]*"|[A-Za-z_]+:|AND\b|OR\b|NOT\b)')


def _tokens(clause: str) -> list[str]:
    out: list[str] = []
    at = 0
    while at < len(clause):
        if clause[at:].strip() == "":
            break
        found = _TOKEN.match(clause, at)
        if found is None:
            raise ValueError(f"cannot read the clause at {clause[at:]!r}")
        out.append(found.group(1))
        at = found.end()
    return out


def clause_matches(clause: str, keys: set[str], names: set[str]) -> bool:
    """Whether a work with these subject ``keys`` and subject ``names`` (in
    lower case) is among a row's books: the row's Solr clause read on the
    work, as Solr would. Only what the rows are written with is read:
    ``subject_key:`` and ``subject:`` on a quoted value or a group of them,
    AND, OR, NOT and brackets, AND before OR."""
    tokens = _tokens(clause)
    at = 0

    def peek() -> Optional[str]:
        return tokens[at] if at < len(tokens) else None

    def take() -> str:
        nonlocal at
        at += 1
        return tokens[at - 1]

    def value(field: str) -> bool:
        def one(token: str) -> bool:
            word = token.strip('"')
            return word in keys if field == "subject_key:" else word.lower() in names

        if peek() != "(":
            return one(take())
        take()
        result: Optional[bool] = None
        op = "OR"
        while peek() != ")":
            token = take()
            if token in ("AND", "OR"):
                op = token
                continue
            hit = one(token)
            result = hit if result is None else (result and hit if op == "AND" else result or hit)
        take()
        return bool(result)

    def term() -> bool:
        token = take()
        if token == "NOT":
            return not term()
        if token == "(":
            result = either()
            take()
            return result
        return value(token)

    def both() -> bool:
        result = term()
        while peek() not in (None, ")", "OR"):
            if peek() == "AND":
                take()
            hit = term()
            result = result and hit
        return result

    def either() -> bool:
        result = both()
        while peek() == "OR":
            take()
            hit = both()
            result = result or hit
        return result

    return either()


def work_interest(subjects: Optional[list[str]]) -> Optional[dict]:
    """The reading interest a work counts for, the most specific it matches:
    an interest that is a subcategory before one that is a whole category,
    so a fantasy romance is Fantasy romance, and not Fantasy or Romance.
    Among interests as specific, the one the most of the work's subjects
    name, ties to the onboarding's order. None for a work in no interest."""
    if not subjects:
        return None
    keys = {subject_key(name) for name in subjects}
    names = {name.strip().lower() for name in subjects}
    best: Optional[tuple[int, int, int]] = None
    found: Optional[dict] = None
    for order, interest in enumerate(READING_INTERESTS):
        if not any(clause_matches(source, keys, names) for source in interest["sources"]):
            continue
        specific = 1 if "subcategory" in interest["target"] else 0
        named = sum(1 for source in interest["sources"] for k in plain_keys(source) if k in keys)
        rank = (specific, named, -order)
        if best is None or rank > best:
            best, found = rank, interest
    return found
