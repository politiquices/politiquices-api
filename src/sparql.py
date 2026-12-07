import re
import sys
import urllib.error
from collections import defaultdict
from functools import lru_cache
from random import randint
from time import sleep
from typing import List

from SPARQLWrapper import SPARQLWrapper, JSON
from cache import all_entities_info
from config import NO_IMAGE, politiquices_endpoint, party_logo_url, wikidata_endpoint, LANG
from data_models import Element, Person, PoliticalParty
from utils import _process_rel_type, invert_relationship

from sparql_prefixes import PREFIXES


# Guards for values pasted into SPARQL f-strings. The queries are plain text sent to
# Fuseki, so anything interpolated unchecked becomes part of the query: start="2100||true"
# turned a year filter into "always true" (SPARQL injection). main.py rejects bad input
# with a 422 first; these are the second barrier, so a caller that forgets to validate
# (a new endpoint, the MCP server, a script) still can't inject.
_YEAR_RE = re.compile(r"[0-9]{4}")
_WIKI_ID_RE = re.compile(r"Q[0-9]+")
_VALUES_RE = re.compile(r"(wd:Q[0-9]+( wd:Q[0-9]+)*)?")


def _checked_year(value) -> int:
    """A year to interpolate: exactly four digits, returned as an int."""
    if not _YEAR_RE.fullmatch(str(value)):
        raise ValueError(f"invalid year: {value!r}")
    return int(value)


def _wiki_ids(wiki_ids) -> str:
    """Wikidata ids (Q123...) as a SPARQL VALUES body: "wd:Q1 wd:Q2 ..."."""
    for wiki_id in wiki_ids:
        if not isinstance(wiki_id, str) or not _WIKI_ID_RE.fullmatch(wiki_id):
            raise ValueError(f"invalid wiki_id: {wiki_id!r}")
    return " ".join("wd:" + wiki_id for wiki_id in wiki_ids)


def _values_body(values: str) -> str:
    """An already-built VALUES body ("wd:Q1 wd:Q2 ...", possibly empty), checked as is."""
    if not _VALUES_RE.fullmatch(values):
        raise ValueError(f"invalid VALUES body: {values!r}")
    return values


# Statistics
def get_nr_articles_per_year():
    # DISTINCT keeps an article from being counted twice in the same year -- e.g. one
    # backing more than one relationship, or (rarely) carrying more than one dc:date triple.
    query = """
        SELECT ?year (COUNT(DISTINCT ?arquivo_doc) AS ?nr_articles)
        WHERE {
          ?x politiquices:url ?arquivo_doc .
          ?arquivo_doc dc:date ?date .
        }
        GROUP BY (YEAR(?date) AS ?year)
        ORDER BY ?year
        """
    result = query_sparql(PREFIXES + "\n" + query, "politiquices")
    nr_articles = {}
    for x in result["results"]["bindings"]:
        nr_articles[int(x["year"]["value"])] = int(x["nr_articles"]["value"])
    return nr_articles


def get_total_nr_of_articles():
    query = """
        SELECT (COUNT(?x) as ?nr_articles) (COUNT(DISTINCT ?x) as ?nr_relationships) WHERE {
            ?x politiquices:url ?y .
        }
        """
    results = query_sparql(PREFIXES + "\n" + query, "politiquices")
    binding = results["results"]["bindings"][0]
    all_articles = binding["nr_articles"]["value"]
    all_relationships = binding["nr_relationships"]["value"]

    query = """
        SELECT (COUNT(?rel) as ?nr_articles) (COUNT(DISTINCT ?rel) as ?nr_relationships) WHERE {
            VALUES ?rel_values {'ent1_opposes_ent2' 'ent2_opposes_ent1'
                                'ent1_supports_ent2' 'ent2_supports_ent1'
                                'mutual_agreement' 'mutual_opposition'} .
            ?rel politiquices:type ?rel_values .
            ?rel politiquices:url ?url .
        }
    """
    results = query_sparql(PREFIXES + "\n" + query, "politiquices")
    binding = results["results"]["bindings"][0]
    no_other_articles = binding["nr_articles"]["value"]
    no_other_relationships = binding["nr_relationships"]["value"]

    return {
        "articles": all_articles,
        "relationships": all_relationships,
        "articles_sentiment": no_other_articles,
        "relationships_sentiment": no_other_relationships,
    }


def get_articles_by_source():
    """Two views of where an article came from, both driven off the same `politiquices:url`
    link used everywhere else -- never a fresh count of a different population, so it stays
    consistent with `nr_all_articles`.

    `provenance` is *how* it was retrieved, read off the URL itself: the archived-page copy
    (arquivo.pt), a live scrape straight from publico.pt (no wayback snapshot), or the
    1994-95 Linguateca/CHAVE corpus (see chave.py) -- pre-dating both. `domains` is *which
    outlet* originally published it (`dc:creator`), independent of how it was retrieved --
    an archived publico.pt page and a live-scraped one both carry creator "publico.pt". The
    Sobre page explains `provenance` in prose and lists `domains` as the "which newspapers"
    breakdown, so PUBLICO-CHAVE (dc:creator for the Linguateca corpus, no real domain to show
    an icon for) is left out of the latter -- `provenance`'s `chave` count already covers it.
    """
    query = """
        SELECT
          (SUM(IF(STRSTARTS(STR(?y), "https://arquivo.pt/"), 1, 0)) AS ?n_arquivo)
          (SUM(IF(STRSTARTS(STR(?y), "https://publico.pt/"), 1, 0)) AS ?n_publico_direct)
          (SUM(IF(STRSTARTS(STR(?y), "https://www.linguateca.pt/"), 1, 0)) AS ?n_chave)
          (COUNT(?y) AS ?total)
        WHERE { ?x politiquices:url ?y . }
        """
    results = query_sparql(PREFIXES + "\n" + query, "politiquices")
    binding = results["results"]["bindings"][0]
    provenance = {
        "arquivo": int(binding["n_arquivo"]["value"]),
        "publico_direct": int(binding["n_publico_direct"]["value"]),
        "chave": int(binding["n_chave"]["value"]),
        "total": int(binding["total"]["value"]),
    }

    query = """
        SELECT ?creator (COUNT(?y) AS ?nr_articles) (MIN(YEAR(?date)) AS ?min_year) (MAX(YEAR(?date)) AS ?max_year)
        WHERE {
            ?x politiquices:url ?y .
            ?y dc:creator ?creator .
            OPTIONAL { ?y dc:date ?date }
        }
        GROUP BY ?creator
        ORDER BY DESC(?nr_articles)
        """
    results = query_sparql(PREFIXES + "\n" + query, "politiquices")
    domains = [
        {
            "domain": x["creator"]["value"],
            "nr_articles": int(x["nr_articles"]["value"]),
            # MIN/MAX YEAR(?date) is unbound for a creator whose articles all lack a
            # dc:date -- doesn't happen in practice (every row currently has both), but
            # SPARQL doesn't guarantee it, so this doesn't assume the binding is there.
            "min_year": int(x["min_year"]["value"]) if "min_year" in x else None,
            "max_year": int(x["max_year"]["value"]) if "max_year" in x else None,
        }
        for x in results["results"]["bindings"]
        if x["creator"]["value"] != "PUBLICO-CHAVE"
    ]

    return {"provenance": provenance, "domains": domains}


def get_persons_articles_freq():
    query = """
        SELECT DISTINCT ?person (COUNT (?url) as ?n_artigos)
        WHERE {
            VALUES ?rel_values {'ent1_opposes_ent2' 'ent2_opposes_ent1'
                                'ent1_supports_ent2' 'ent2_supports_ent1'} .

            ?rel politiquices:type ?rel_values .
            { ?rel politiquices:ent1 ?person .} UNION { ?rel politiquices:ent2 ?person . }
            ?rel politiquices:url ?url .
            ?rel politiquices:type ?rel_type .
        }
        GROUP BY ?person
        HAVING (?n_artigos > 0)
        ORDER BY DESC(?n_artigos)
        """
    results = query_sparql(PREFIXES + "\n" + query, "politiquices")
    top_freq = []
    for x in results["results"]["bindings"]:
        try:
            top_freq.append(
                {
                    "person": all_entities_info[x["person"]["value"].split("/")[-1]]["name"],
                    "freq": x["n_artigos"]["value"],
                }
            )
        except KeyError:
            print("KeyError: ", x["person"]["value"].split("/")[-1])

    return top_freq


# Political Parties
def get_wiki_id_affiliated_with_party(political_party: str):
    query = f"""
        SELECT DISTINCT ?wiki_id {{
            ?wiki_id wdt:P102 wd:{political_party}; .
        }}
    """
    results = query_sparql(PREFIXES + "\n" + query, "wikidata")
    return [x["wiki_id"]["value"].split("/")[-1] for x in results["results"]["bindings"]]


# Personality Information
def _year(binding):
    """Year of an xsd:dateTime SPARQL binding ("2019-07-17T00:00:00Z" -> 2019), or None."""
    if not binding:
        return None
    try:
        return int(binding["value"].lstrip("+")[:4])
    except ValueError:
        return None


def _parties_from_bindings(bindings):
    """P102 statement bindings (?political_party, ?political_party_label and the
    optional ?party_start/?party_end/?party_dissolved) of one person -> their parties,
    most recent first.

    One entry per party, even when the person left and rejoined (several P102
    statements) or a statement carries more than one start/end qualifier: the span
    is the earliest start to the latest end, and the membership is current if any
    statement for it has no end date -- unless the party itself was dissolved (P576),
    in which case an undated membership ended with the party at the latest."""
    parties = {}
    open_ended = set()
    for e in bindings:
        party_wiki_id = e["political_party"]["value"].split("/")[-1]
        party = parties.setdefault(
            party_wiki_id,
            PoliticalParty(
                wiki_id=party_wiki_id,
                name=e["political_party_label"]["value"],
                image_url=party_logo_url(party_wiki_id),
            ),
        )
        start = _year(e.get("party_start"))
        end = _year(e.get("party_end")) or _year(e.get("party_dissolved"))
        if start is not None and (party.start_year is None or start < party.start_year):
            party.start_year = start
        if end is None:
            open_ended.add(party_wiki_id)
        elif party.end_year is None or end > party.end_year:
            party.end_year = end

    for party in parties.values():
        party.current = party.wiki_id in open_ended
        if party.current:
            party.end_year = None
    # Most recent first: current memberships, then by end/start year descending;
    # parties with no dates at all go last.
    return sorted(
        parties.values(),
        key=lambda p: (p.current, p.end_year or p.start_year or 0, p.start_year or 0),
        reverse=True,
    )


def get_all_persons_latest_party():
    """wiki_id -> most recent party, for every person with a P102 statement. One query
    for everyone instead of get_person_info's one per person: the relations panel and
    the personalities list show a logo beside each face, dozens per page."""
    query = f"""
        SELECT ?person ?political_party ?political_party_label ?party_start ?party_end ?party_dissolved
        WHERE {{
            ?person p:P102 ?political_partyStmnt.
            ?political_partyStmnt ps:P102 ?political_party.
            ?political_party rdfs:label ?political_party_label
                FILTER(LANG(?political_party_label)="{LANG}").
            OPTIONAL {{ ?political_partyStmnt pq:P580 ?party_start. }}
            OPTIONAL {{ ?political_partyStmnt pq:P582 ?party_end. }}
            OPTIONAL {{ ?political_party wdt:P576 ?party_dissolved. }}
        }}
    """
    results = query_sparql(PREFIXES + "\n" + query, "wikidata")
    by_person = defaultdict(list)
    for e in results["results"]["bindings"]:
        by_person[e["person"]["value"].split("/")[-1]].append(e)
    return {wiki_id: _parties_from_bindings(bindings)[0] for wiki_id, bindings in by_person.items()}


def get_person_info(wiki_id):
    query = f"""
        SELECT ?name ?image_url ?political_party_logo ?political_party ?political_party_label
               ?party_start ?party_end ?party_dissolved
        WHERE {{
            OPTIONAL {{ wd:{wiki_id} rdfs:label ?name_pt   . FILTER(LANG(?name_pt)   = "pt") }}
            OPTIONAL {{ wd:{wiki_id} rdfs:label ?name_ptbr . FILTER(LANG(?name_ptbr) = "pt-br") }}
            OPTIONAL {{ wd:{wiki_id} rdfs:label ?name_en   . FILTER(LANG(?name_en)   = "en") }}
            OPTIONAL {{ wd:{wiki_id} rdfs:label ?name_mul  . FILTER(LANG(?name_mul)  = "mul") }}
            BIND(COALESCE(?name_pt, ?name_ptbr, ?name_en, ?name_mul) AS ?name)
            FILTER(BOUND(?name))
            OPTIONAL {{ wd:{wiki_id} wdt:P18 ?image_url. }}
            OPTIONAL {{
                wd:{wiki_id} p:P102 ?political_partyStmnt.
                ?political_partyStmnt ps:P102 ?political_party.
                ?political_party rdfs:label ?political_party_label
                    FILTER(LANG(?political_party_label)="{LANG}").
                OPTIONAL {{ ?political_party wdt:P154 ?political_party_logo. }}
                OPTIONAL {{ ?political_partyStmnt pq:P580 ?party_start. }}
                OPTIONAL {{ ?political_partyStmnt pq:P582 ?party_end. }}
                OPTIONAL {{ ?political_party wdt:P576 ?party_dissolved. }}
            }}
        }}
    """
    results = query_sparql(PREFIXES + "\n" + query, "wikidata")

    name = None
    image_url = None
    for e in results["results"]["bindings"]:
        if not name:
            name = e["name"]["value"]
        if not image_url:
            image_url = e["image_url"]["value"] if "image_url" in e else NO_IMAGE
    parties = _parties_from_bindings(b for b in results["results"]["bindings"] if "political_party" in b)

    results = get_person_detailed_info(wiki_id)

    return Person(
        wiki_id=wiki_id,
        name=name,
        image_url=image_url,
        parties=parties,
        positions=results["position"],
        education=results["education"],
        occupations=results["occupation"],
        governments=results["government"],
        assemblies=results["assembly"],
    )


def get_person_detailed_info(wiki_id):
    occupation_query = f"""
        SELECT DISTINCT ?occupation ?occupation_label
        WHERE {{
          wd:{wiki_id} p:P106 ?occupationStmnt .
          ?occupationStmnt ps:P106 ?occupation .
          ?occupation rdfs:label ?occupation_label FILTER(LANG(?occupation_label) = "{LANG}").
        }}
        """

    education_query = f"""
        SELECT DISTINCT ?educatedAt ?educatedAt_label
        WHERE {{
            wd:{wiki_id} p:P69 ?educatedAtStmnt .
            ?educatedAtStmnt ps:P69 ?educatedAt .
            ?educatedAt rdfs:label ?educatedAt_label FILTER(LANG(?educatedAt_label) = "{LANG}").
            }}
        """

    positions_query = f"""
        SELECT DISTINCT ?position ?position_label
        WHERE {{
            wd:{wiki_id} p:P39 ?positionStmnt .
            ?positionStmnt ps:P39 ?position .
             ?position rdfs:label ?position_label FILTER(LANG(?position_label) = "{LANG}").
        }}
        """

    governments_query = f"""
        SELECT DISTINCT ?government ?government_label
        WHERE {{
            wd:{wiki_id} p:P39 ?positionStmnt .
            ?positionStmnt pq:P5054 ?government .
            ?government rdfs:label ?government_label . FILTER(LANG(?government_label) = "{LANG}") .
        }}"""

    assemblies_query = f"""
        SELECT DISTINCT ?parliamentary_term ?parliamentary_term_label
        WHERE {{
            wd:{wiki_id} p:P39 ?positionStmnt .
            ?positionStmnt pq:P2937 ?parliamentary_term.
            ?parliamentary_term rdfs:label ?parliamentary_term_label .
            FILTER(LANG(?parliamentary_term_label) = "{LANG}").
        }}"""

    results = query_sparql(PREFIXES + "\n" + occupation_query, "wikidata")
    occupations = []
    for x in results["results"]["bindings"]:
        if x["occupation_label"]["value"] == "político":
            continue
        occupations.append(Element(x["occupation"]["value"], x["occupation_label"]["value"]))

    results = query_sparql(PREFIXES + "\n" + education_query, "wikidata")
    education = [
        Element(x["educatedAt"]["value"], x["educatedAt_label"]["value"]) for x in results["results"]["bindings"]
    ]

    results = query_sparql(PREFIXES + "\n" + positions_query, "wikidata")
    positions = [Element(x["position"]["value"], x["position_label"]["value"]) for x in results["results"]["bindings"]]

    results = query_sparql(PREFIXES + "\n" + governments_query, "wikidata")
    governments = [
        Element(x["government"]["value"], x["government_label"]["value"]) for x in results["results"]["bindings"]
    ]

    results = query_sparql(PREFIXES + "\n" + assemblies_query, "wikidata")

    assemblies = [
        Element(x["parliamentary_term"]["value"], x["parliamentary_term_label"]["value"])
        for x in results["results"]["bindings"]
    ]

    return {
        "education": education,
        "occupation": occupations,
        "position": positions,
        "government": governments,
        "assembly": assemblies,
    }


def get_person_offices(wiki_id):
    """Every public office (P39) with its start/end dates and, when Wikidata has them, the
    government (P5054) or parliamentary term (P2937) it belongs to -- one entry per P39
    statement, oldest first, undated ones last. get_person_detailed_info() returns the
    same offices without dates for the web app; the MCP server needs the dates to answer
    "after X left the government" questions."""
    query = f"""
        SELECT ?office ?office_label ?start ?end ?government ?government_label ?term ?term_label
        WHERE {{
            wd:{wiki_id} p:P39 ?stmt .
            ?stmt ps:P39 ?office .
            ?office rdfs:label ?office_label FILTER(LANG(?office_label) = "{LANG}") .
            OPTIONAL {{ ?stmt pq:P580 ?start . }}
            OPTIONAL {{ ?stmt pq:P582 ?end . }}
            OPTIONAL {{
                ?stmt pq:P5054 ?government .
                ?government rdfs:label ?government_label FILTER(LANG(?government_label) = "{LANG}") .
            }}
            OPTIONAL {{
                ?stmt pq:P2937 ?term .
                ?term rdfs:label ?term_label FILTER(LANG(?term_label) = "{LANG}") .
            }}
        }}
        """
    results = query_sparql(PREFIXES + "\n" + query, "wikidata")

    def element(binding, key):
        if key not in binding:
            return None
        return {"wiki_id": binding[key]["value"].split("/")[-1], "label": binding[f"{key}_label"]["value"]}

    offices = []
    for b in results["results"]["bindings"]:
        offices.append(
            {
                "wiki_id": b["office"]["value"].split("/")[-1],
                "label": b["office_label"]["value"],
                "start": b["start"]["value"][:10] if "start" in b else None,
                "end": b["end"]["value"][:10] if "end" in b else None,
                "government": element(b, "government"),
                "term": element(b, "term"),
            }
        )
    offices.sort(key=lambda o: (o["start"] is None, o["start"] or ""))
    return offices


def _group_bindings_by_rel(bindings):
    """Group flat, article-level SPARQL bindings that share the same ?rel blank node into one
    list per relationship, preserving encounter order. A relationship can now be backed by
    several near-duplicate source articles (create_rdf_graph.py's dedup merge), so a query that
    joins on politiquices:url returns one row per article -- this collapses those back into
    one group per underlying relationship. The blank-node label is only unique within this one
    query response; it must never be treated as a persistent identifier."""
    groups, order = {}, []
    for binding in bindings:
        rel_id = binding["rel"]["value"]
        if rel_id not in groups:
            groups[rel_id] = []
            order.append(rel_id)
        groups[rel_id].append(binding)
    return [groups[rel_id] for rel_id in order]


# Person relationships
def _classify_person_relationship(binding, wiki_id):
    """One SPARQL binding + the focal wiki_id -> (rel_type, other_ent_url,
    other_ent_name, focus_ent) from wiki_id's perspective, or None if the binding
    doesn't resolve to a known rel_type/side. Shared by get_person_relationships
    (full history) and get_person_relationships_for_year (year-filtered), so the
    two queries can't drift on how a raw ent1_opposes_ent2/ent2_supports_ent1/
    mutual_*/other triple maps onto this person's opposes/supports/opposed_by/
    supported_by/... bucket."""
    # pylint: disable=too-many-branches, too-many-return-statements
    ent1_wiki = binding["ent1"]["value"].split("/")[-1].strip()
    ent2_wiki = binding["ent2"]["value"].split("/")[-1].strip()
    raw_type = binding["rel_type"]["value"]

    if raw_type == "ent1_supports_ent2":
        if wiki_id == ent1_wiki:
            return (
                "supports",
                ent2_wiki,
                binding["ent2_str"]["value"].split("/")[-1],
                binding["ent1_str"]["value"].split("/")[-1],
            )
        if wiki_id == ent2_wiki:
            return (
                "supported_by",
                ent1_wiki,
                binding["ent1_str"]["value"].split("/")[-1],
                binding["ent2_str"]["value"].split("/")[-1],
            )
        return None

    if raw_type == "ent1_opposes_ent2":
        if wiki_id == ent1_wiki:
            return (
                "opposes",
                ent2_wiki,
                binding["ent2_str"]["value"].split("/")[-1],
                binding["ent1_str"]["value"].split("/")[-1],
            )
        if wiki_id == ent2_wiki:
            return (
                "opposed_by",
                ent1_wiki,
                binding["ent1_str"]["value"].split("/")[-1],
                binding["ent2_str"]["value"].split("/")[-1],
            )
        return None

    if raw_type == "ent2_supports_ent1":
        if wiki_id == ent2_wiki:
            return (
                "supports",
                ent1_wiki,
                binding["ent1_str"]["value"].split("/")[-1],
                binding["ent2_str"]["value"].split("/")[-1],
            )
        if wiki_id == ent1_wiki:
            return (
                "supported_by",
                ent2_wiki,
                binding["ent2_str"]["value"].split("/")[-1],
                binding["ent1_str"]["value"].split("/")[-1],
            )
        return None

    if raw_type == "ent2_opposes_ent1":
        if wiki_id == ent2_wiki:
            return (
                "opposes",
                ent1_wiki,
                binding["ent1_str"]["value"].split("/")[-1],
                binding["ent2_str"]["value"].split("/")[-1],
            )
        if wiki_id == ent1_wiki:
            return (
                "opposed_by",
                ent2_wiki,
                binding["ent2_str"]["value"].split("/")[-1],
                binding["ent1_str"]["value"].split("/")[-1],
            )
        return None

    if raw_type == "other":
        if wiki_id == ent1_wiki:
            return (
                "other",
                ent2_wiki,
                binding["ent2_str"]["value"].split("/")[-1],
                binding["ent1_str"]["value"].split("/")[-1],
            )
        if wiki_id == ent2_wiki:
            return (
                "other_by",
                ent1_wiki,
                binding["ent1_str"]["value"].split("/")[-1],
                binding["ent2_str"]["value"].split("/")[-1],
            )
        return None

    if raw_type == "mutual_agreement":
        print("mutual_agreement")
        if wiki_id == ent1_wiki:
            return (
                "mutual_agreement",
                ent2_wiki,
                binding["ent2_str"]["value"].split("/")[-1],
                binding["ent1_str"]["value"].split("/")[-1],
            )
        if wiki_id == ent2_wiki:
            return (
                "mutual_agreement",
                ent1_wiki,
                binding["ent1_str"]["value"].split("/")[-1],
                binding["ent2_str"]["value"].split("/")[-1],
            )
        return None

    if raw_type == "mutual_opposition":
        print("mutual_opposition")
        if wiki_id == ent1_wiki:
            return (
                "mutual_opposition",
                ent2_wiki,
                binding["ent2_str"]["value"].split("/")[-1],
                binding["ent1_str"]["value"].split("/")[-1],
            )
        if wiki_id == ent2_wiki:
            return (
                "mutual_opposition",
                ent1_wiki,
                binding["ent1_str"]["value"].split("/")[-1],
                binding["ent2_str"]["value"].split("/")[-1],
            )
        return None

    print("unknown rel_type:", binding)
    return None


def get_person_relationships(wiki_id):
    query = f"""
        SELECT DISTINCT ?rel ?arquivo_doc ?date ?creator ?publisher ?title ?description ?rel_type ?ent1 ?ent1_str ?ent2 ?ent2_str
        WHERE {{
         {{ ?rel politiquices:ent1 wd:{wiki_id} }} UNION {{?rel politiquices:ent2 wd:{wiki_id} }}

            ?rel politiquices:type ?rel_type.

             ?rel politiquices:ent1 ?ent1 ;
                  politiquices:ent2 ?ent2 ;
                  politiquices:ent1_str ?ent1_str ;
                  politiquices:ent2_str ?ent2_str ;
                  politiquices:url ?arquivo_doc .

              ?arquivo_doc dc:title ?title ;
                           dc:description ?description;
                           dc:creator ?creator;
                           dc:publisher ?publisher;
                           dc:date  ?date .
        }}
        ORDER BY ASC(?date)
        """

    results = query_sparql(PREFIXES + "\n" + query, "politiquices")
    relations = defaultdict(list)

    for group in _group_bindings_by_rel(results["results"]["bindings"]):
        first = group[0]
        classified = _classify_person_relationship(first, wiki_id)
        if classified is None:
            continue
        rel_type, other_ent_url, other_ent_name, focus_ent = classified

        try:
            articles = sorted(
                (
                    {
                        "arquivo_doc": e["arquivo_doc"]["value"],
                        "title": e["title"]["value"],
                        "domain": e["creator"]["value"],
                        "original_url": e["publisher"]["value"],
                        "paragraph": e["description"]["value"],
                        "date": e["date"]["value"].split("T")[0],
                    }
                    for e in group
                ),
                key=lambda a: a["date"],
            )
            relations[rel_type].append(
                {
                    "ent1_id": wiki_id,
                    "ent1_img": all_entities_info[wiki_id]["image_url"],
                    "ent1_str": focus_ent,
                    "ent2_id": other_ent_url,
                    "ent2_img": all_entities_info[other_ent_url]["image_url"],
                    "ent2_str": other_ent_name,
                    "rel_type": rel_type,
                    "date": articles[0]["date"],
                    "articles": articles,
                }
            )
        except KeyError as error:
            print("KeyError:", error)
            continue

    all_relationships = []
    sentiment_only = []
    for rel_type in relations.keys():  # pylint: disable=consider-using-dict-items
        all_relationships.extend(relations[rel_type])
        if rel_type in {"opposes", "supports"}:
            sentiment_only.extend(relations[rel_type])

    relations["all"] = sorted(all_relationships, key=lambda x: x["date"], reverse=True)
    relations["sentiment"] = sorted(sentiment_only, key=lambda x: x["date"], reverse=True)

    return relations


@lru_cache(maxsize=256)
def get_person_relationships_for_year(wiki_id, year):
    query = f"""
        SELECT DISTINCT ?rel ?arquivo_doc ?date ?creator ?publisher ?title ?description ?rel_type ?ent1 ?ent1_str ?ent2 ?ent2_str
        WHERE {{
         {{ ?rel politiquices:ent1 wd:{wiki_id} }} UNION {{ ?rel politiquices:ent2 wd:{wiki_id} }}

            ?rel politiquices:type ?rel_type.

             ?rel politiquices:ent1 ?ent1 ;
                  politiquices:ent2 ?ent2 ;
                  politiquices:ent1_str ?ent1_str ;
                  politiquices:ent2_str ?ent2_str ;
                  politiquices:url ?arquivo_doc .

              ?arquivo_doc dc:title ?title ;
                           dc:description ?description;
                           dc:creator ?creator;
                           dc:publisher ?publisher;
                           dc:date  ?date . FILTER(YEAR(?date) = {year})
        }}
        ORDER BY ASC(?date)
        """

    results = query_sparql(PREFIXES + "\n" + query, "politiquices")
    relationships = []
    for group in _group_bindings_by_rel(results["results"]["bindings"]):
        first = group[0]
        classified = _classify_person_relationship(first, wiki_id)
        if classified is None:
            continue
        rel_type, other_ent_url, other_ent_name, focus_ent = classified
        try:
            articles = sorted(
                (
                    {
                        "arquivo_doc": e["arquivo_doc"]["value"],
                        "title": e["title"]["value"],
                        "domain": e["creator"]["value"],
                        "original_url": e["publisher"]["value"],
                        "paragraph": e["description"]["value"],
                        "date": e["date"]["value"].split("T")[0],
                    }
                    for e in group
                ),
                key=lambda a: a["date"],
            )
            relationships.append(
                {
                    "ent1_id": wiki_id,
                    "ent1_img": all_entities_info[wiki_id]["image_url"],
                    "ent1_str": focus_ent,
                    "ent2_id": other_ent_url,
                    "ent2_img": all_entities_info[other_ent_url]["image_url"],
                    "ent2_str": other_ent_name,
                    "rel_type": rel_type,
                    "date": articles[0]["date"],
                    "articles": articles,
                }
            )
        except KeyError as error:
            print("KeyError:", error)
            continue

    return sorted(relationships, key=lambda x: x["date"], reverse=True)


def _ranked_related(rels_by_person):
    """One entry per related person, most frequent first. `rels_by_person` maps a
    wiki_id to one (score, year) pair per relationship; `scores` and `years` stay
    parallel lists, one item per relationship, so the frontend can re-count `freq`
    under a score filter or a year range without asking again (see buildGraph.js's
    effectiveFreq). `year` is the relationship's earliest article, the same year the
    personality page's sentiment chart counts it under."""
    total = sum(len(v) for v in rels_by_person.values())
    related = [
        {
            "wiki_id": k,
            "name": all_entities_info[k]["name"],
            "image_url": all_entities_info[k]["image_url"],
            "freq": len(v),
            "relative": str(round(len(v) / total * 100, 2)) + "%",
            "scores": [score for score, _ in v],
            "years": [year for _, year in v],
        }
        for k, v in rels_by_person.items()
        if k in all_entities_info
    ]
    return sorted(related, key=lambda x: x["freq"], reverse=True)


def get_top_relationships(wiki_id):
    # get all the relationships where the person acts as subject, i.e: opposes and supports
    query = f"""
        SELECT ?rel_type ?ent2 (SAMPLE(?score_) AS ?score) (MIN(?date_) AS ?date)
        WHERE {{
          {{
            ?rel politiquices:ent1 wd:{wiki_id};
                 politiquices:ent2 ?ent2;
                 politiquices:type ?rel_type.
                 FILTER(REGEX((?rel_type), "^ent1_opposes|ent1_supports"))
          }}
          UNION
          {{
            ?rel politiquices:ent2 wd:{wiki_id};
                 politiquices:ent1 ?ent2;
                 politiquices:type ?rel_type.
                 FILTER(REGEX((?rel_type), "^ent2_opposes|ent2_supports"))
          }}
          OPTIONAL {{ ?rel politiquices:score ?score_ . }}
          OPTIONAL {{ ?rel politiquices:url ?arquivo_doc . ?arquivo_doc dc:date ?date_ . }}
        }}
        GROUP BY ?rel ?rel_type ?ent2
        """
    results = query_sparql(PREFIXES + "\n" + query, "politiquices")
    # lists of individual scores, not counts -- a relationship predating the classifier
    # score field contributes None, kept (not dropped) so the dev-only score filter can
    # tell "no data" apart from "out of range" (see buildGraph.js's effectiveFreq)
    person_as_subject = defaultdict(lambda: defaultdict(list))
    for x in results["results"]["bindings"]:
        other_person = x["ent2"]["value"].split("/")[-1]
        score = float(x["score"]["value"]) if "score" in x else None
        year = _year(x.get("date"))
        if "opposes" in x["rel_type"]["value"]:
            person_as_subject["who_person_opposes"][other_person].append((score, year))
        if "supports" in x["rel_type"]["value"]:
            person_as_subject["who_person_supports"][other_person].append((score, year))

    # get all the relationships where the person acts as target, i.e.: is opposed/supported by
    query = f"""
        SELECT ?rel_type ?ent2 (SAMPLE(?score_) AS ?score) (MIN(?date_) AS ?date)
        WHERE {{
          {{
            ?rel politiquices:ent1 wd:{wiki_id};
                 politiquices:ent2 ?ent2;
                 politiquices:type ?rel_type.
                 FILTER(REGEX((?rel_type), "^ent2_opposes|ent2_supports"))
          }}
          UNION
          {{
            ?rel politiquices:ent2 wd:{wiki_id};
                 politiquices:ent1 ?ent2;
                 politiquices:type ?rel_type.
                 FILTER(REGEX((?rel_type), "^ent1_opposes|ent1_supports"))
          }}
          OPTIONAL {{ ?rel politiquices:score ?score_ . }}
          OPTIONAL {{ ?rel politiquices:url ?arquivo_doc . ?arquivo_doc dc:date ?date_ . }}
        }}
        GROUP BY ?rel ?rel_type ?ent2
        """
    results = query_sparql(PREFIXES + "\n" + query, "politiquices")
    person_as_target = defaultdict(lambda: defaultdict(list))
    for x in results["results"]["bindings"]:
        other_person = x["ent2"]["value"].split("/")[-1]
        score = float(x["score"]["value"]) if "score" in x else None
        year = _year(x.get("date"))
        if "opposes" in x["rel_type"]["value"]:
            person_as_target["who_opposes_person"][other_person].append((score, year))
        if "supports" in x["rel_type"]["value"]:
            person_as_target["who_supports_person"][other_person].append((score, year))

    # mutual_agreement/mutual_opposition stay a single triple in the graph (see
    # keep-mutual-relation-classes in project memory -- expanding them there would double
    # COUNT(?rel) totals and break comparability with the hand annotations) but are fanned out
    # here into both directions: wiki_id is simultaneously subject and target of the same
    # relationship, so one instance contributes to both person_as_subject and person_as_target
    # under the matching sign. The personality graph then draws it as two arcs, same colour --
    # exactly like two separate directional relationships would.
    query = f"""
        SELECT ?rel_type ?ent2 (SAMPLE(?score_) AS ?score) (MIN(?date_) AS ?date)
        WHERE {{
          {{
            ?rel politiquices:ent1 wd:{wiki_id};
                 politiquices:ent2 ?ent2;
                 politiquices:type ?rel_type.
          }}
          UNION
          {{
            ?rel politiquices:ent2 wd:{wiki_id};
                 politiquices:ent1 ?ent2;
                 politiquices:type ?rel_type.
          }}
          FILTER(?rel_type = "mutual_agreement" || ?rel_type = "mutual_opposition")
          OPTIONAL {{ ?rel politiquices:score ?score_ . }}
          OPTIONAL {{ ?rel politiquices:url ?arquivo_doc . ?arquivo_doc dc:date ?date_ . }}
        }}
        GROUP BY ?rel ?rel_type ?ent2
        """
    results = query_sparql(PREFIXES + "\n" + query, "politiquices")
    for x in results["results"]["bindings"]:
        other_person = x["ent2"]["value"].split("/")[-1]
        score = float(x["score"]["value"]) if "score" in x else None
        year = _year(x.get("date"))
        if x["rel_type"]["value"] == "mutual_opposition":
            person_as_subject["who_person_opposes"][other_person].append((score, year))
            person_as_target["who_opposes_person"][other_person].append((score, year))
        else:  # mutual_agreement
            person_as_subject["who_person_supports"][other_person].append((score, year))
            person_as_target["who_supports_person"][other_person].append((score, year))

    return {
        "who_person_opposes": _ranked_related(person_as_subject["who_person_opposes"]),
        "who_person_supports": _ranked_related(person_as_subject["who_person_supports"]),
        "who_opposes_person": _ranked_related(person_as_target["who_opposes_person"]),
        "who_supports_person": _ranked_related(person_as_target["who_supports_person"]),
    }


def get_person_relationships_by_year(wiki_id, rel_type, ent="ent1"):
    # A relationship's source articles can straddle a year boundary (the earliest one
    # reported it, near-duplicates followed a few days later) -- grouping by ?rel first
    # and taking each relationship's earliest date makes sure it lands in exactly one
    # year bucket, the same MIN-date convention already used by get_timeline_personalities.
    query = f"""
        SELECT ?year (COUNT(?rel) AS ?nr_relationships) (SUM(?nr_articles_for_rel) AS ?nr_articles)
        WHERE {{
          {{ SELECT ?rel (MIN(?date) AS ?min_date) (COUNT(?arquivo_doc) AS ?nr_articles_for_rel)
             WHERE {{
                  ?rel politiquices:{ent} wd:{wiki_id} .
                  ?rel politiquices:type ?rel_type . FILTER (?rel_type = "{rel_type}")
                  ?rel politiquices:url ?arquivo_doc .
                  ?arquivo_doc dc:date ?date .
             }} GROUP BY ?rel }}
        }}
    GROUP BY (YEAR(?min_date) AS ?year)
    ORDER BY ?year
    """
    result = query_sparql(PREFIXES + "\n" + query, "politiquices")
    # dicts are insertion ordered
    year_data = {}
    for x in result["results"]["bindings"]:
        year = x["year"]["value"]
        year_data[str(year)] = {
            "nr_relationships": int(x["nr_relationships"]["value"]),
            "nr_articles": int(x["nr_articles"]["value"]),
        }

    return year_data


# relationship queries
@lru_cache(maxsize=50)
def get_relationship_between_two_persons(wiki_id_one, wiki_id_two, rel_type, start_year, end_year):

    rel_type, rel_type_inverted = _process_rel_type(rel_type)
    start_year, end_year = _checked_year(start_year), _checked_year(end_year)

    query = f"""
        SELECT DISTINCT ?rel ?arquivo_doc ?creator ?publisher ?date ?title ?description ?rel_type ?ent1 ?ent1_str ?ent2 ?ent2_str
        WHERE {{
            {{
              ?rel politiquices:ent1 wd:{wiki_id_one};
                   politiquices:ent2 wd:{wiki_id_two};
                   politiquices:url ?arquivo_doc;
                   politiquices:ent1 ?ent1;
                   politiquices:ent2 ?ent2;
                   politiquices:ent1_str ?ent1_str;
                   politiquices:ent2_str ?ent2_str;
                   politiquices:type ?rel_type. FILTER REGEX(?rel_type, '{rel_type}')

              ?arquivo_doc dc:title ?title ;
                           dc:description ?description;
                           dc:creator ?creator;
                           dc:publisher ?publisher;
                           dc:date ?date . FILTER(YEAR(?date)>={start_year} && YEAR(?date)<={end_year})
           }}
           UNION
           {{
              ?rel politiquices:ent2 wd:{wiki_id_one};
                   politiquices:ent1 wd:{wiki_id_two};
                   politiquices:url ?arquivo_doc;
                   politiquices:ent1 ?ent1;
                   politiquices:ent2 ?ent2;
                   politiquices:ent1_str ?ent1_str;
                   politiquices:ent2_str ?ent2_str;
                   politiquices:type ?rel_type. FILTER REGEX(?rel_type, '{rel_type_inverted}')

              ?arquivo_doc dc:title ?title;
                           dc:description ?description;
                           dc:creator ?creator;
                           dc:publisher ?publisher;
                           dc:date ?date . FILTER(YEAR(?date)>={start_year} && YEAR(?date)<={end_year})

           }}
        }}
        ORDER BY ASC(?date)
        """

    result = query_sparql(PREFIXES + "\n" + query, "politiquices")
    relationships = []
    for group in _group_bindings_by_rel(result["results"]["bindings"]):
        first = group[0]
        rel_type_result = first["rel_type"]["value"]
        # When the UNION's second branch matched, the triple stores ent1=wiki_id_two and
        # ent2=wiki_id_one. Detect this and invert rel_type so it stays consistent with
        # ent1_id=wiki_id_one / ent2_id=wiki_id_two.
        ent1_wiki_id = first["ent1"]["value"].split("/")[-1]
        if ent1_wiki_id == wiki_id_two:
            rel_type_result = invert_relationship(rel_type_result)
        articles = sorted(
            (
                {
                    "arquivo_doc": x["arquivo_doc"]["value"],
                    "date": x["date"]["value"],
                    "title": x["title"]["value"],
                    "domain": x["creator"]["value"],
                    "original_url": x["publisher"]["value"],
                    "paragraph": x["description"]["value"],
                }
                for x in group
            ),
            key=lambda a: a["date"],
        )
        relationships.append(
            {
                "date": articles[0]["date"],
                "rel_type": rel_type_result,
                "ent1_id": wiki_id_one,
                "ent1_str": all_entities_info[wiki_id_one]["name"],
                "ent2_id": wiki_id_two,
                "ent2_str": all_entities_info[wiki_id_two]["name"],
                "ent1_img": all_entities_info[wiki_id_one]["image_url"],
                "ent2_img": all_entities_info[wiki_id_two]["image_url"],
                "articles": articles,
            }
        )

    relationships.sort(key=lambda r: r["date"])
    return relationships


def _party_members_values(party):
    """The party's members as a SPARQL VALUES body ("wd:Q1 wd:Q2 ...").

    Looked up once, up front, rather than through a federated SERVICE call inside the
    relationships query: Jena evaluated that SERVICE once per UNION row (375 calls for
    PS x Costa in a single year), which hit the 30s query timeout and took Jena down
    locally, and in production the jena_sparql hostname isn't even a URI Jena accepts.
    Members missing from all_entities_info are dropped, since the results are named
    from it."""
    members = [m for m in get_wiki_id_affiliated_with_party(party) if m in all_entities_info]
    return " ".join(f"wd:{m}" for m in members)


@lru_cache(maxsize=50)
def get_relationship_between_party_and_person(party, person, rel_type, start_year, end_year):
    rel_type, rel_type_inverted = _process_rel_type(rel_type)
    start_year, end_year = _checked_year(start_year), _checked_year(end_year)
    members = _party_members_values(party)

    query = f"""
        SELECT DISTINCT ?rel ?ent1 ?ent1_str ?ent2 ?ent2_str ?rel_type ?branch ?arquivo_doc ?date ?title ?description ?creator ?publisher
        WHERE {{
            VALUES ?ent1 {{ {members} }}
            {{
                ?rel politiquices:ent1 ?ent1;
                     politiquices:ent2 ?ent2 . FILTER(?ent2=wd:{person})
                ?rel politiquices:ent1_str ?ent1_str;
                     politiquices:ent2_str ?ent2_str;
                     politiquices:url ?arquivo_doc;
                     politiquices:type ?rel_type. FILTER REGEX(?rel_type, '{rel_type}')
                ?arquivo_doc dc:title ?title;
                             dc:description ?description;
                             dc:creator ?creator;
                             dc:publisher ?publisher;
                             dc:date ?date. FILTER(YEAR(?date)>={start_year} && YEAR(?date)<={end_year})
                BIND("direct" AS ?branch)
             }}
                UNION
            {{
                ?rel politiquices:ent2 ?ent1;
                     politiquices:ent1 ?ent2 . FILTER(?ent2=wd:{person})
                ?rel politiquices:ent1_str ?ent1_str;
                     politiquices:ent2_str ?ent2_str;
                     politiquices:url ?arquivo_doc;
                     politiquices:type ?rel_type. FILTER REGEX(?rel_type, '{rel_type_inverted}')

                ?arquivo_doc dc:title ?title;
                             dc:description ?description;
                             dc:creator ?creator;
                             dc:publisher ?publisher;
                             dc:date ?date. FILTER(YEAR(?date)>={start_year} && YEAR(?date)<={end_year})
                BIND("inverted" AS ?branch)

             }}
        }}
        ORDER BY DESC(?date)
        """

    result = query_sparql(PREFIXES + "\n" + query, "politiquices")
    relationships = []
    for group in _group_bindings_by_rel(result["results"]["bindings"]):
        first = group[0]
        articles = sorted(
            (
                {
                    "arquivo_doc": x["arquivo_doc"]["value"],
                    "date": x["date"]["value"],
                    "title": x["title"]["value"],
                    "domain": x["creator"]["value"],
                    "original_url": x["publisher"]["value"],
                    "paragraph": x["description"]["value"],
                }
                for x in group
            ),
            key=lambda a: a["date"],
        )
        ent1_id = first["ent1"]["value"].split("/")[-1]
        ent2_id = first["ent2"]["value"].split("/")[-1]
        # The UNION's "inverted" branch aliases ent1/ent2 to the raw triple's ent2/ent1 (so
        # the party member is always ent1, the person always ent2, as with the ids above) --
        # but ?rel_type is bound straight off the triple's own (un-aliased) type property, so
        # it still describes the raw, un-swapped orientation and needs the same inversion.
        rel_type_result = first["rel_type"]["value"]
        if first["branch"]["value"] == "inverted":
            rel_type_result = invert_relationship(rel_type_result)
        relationships.append(
            {
                "date": articles[0]["date"],
                "rel_type": rel_type_result,
                "ent1_id": ent1_id,
                "ent1_str": all_entities_info[ent1_id]["name"],
                "ent2_id": ent2_id,
                "ent2_str": all_entities_info[ent2_id]["name"],
                "ent1_img": all_entities_info[ent1_id]["image_url"],
                "ent2_img": all_entities_info[ent2_id]["image_url"],
                "articles": articles,
            }
        )

    relationships.sort(key=lambda r: r["date"], reverse=True)
    return relationships


@lru_cache(maxsize=50)
def get_relationship_between_person_and_party(person, party, relation, start_year, end_year):
    rel_type, rel_type_inverted = _process_rel_type(relation)
    start_year, end_year = _checked_year(start_year), _checked_year(end_year)
    members = _party_members_values(party)

    query = f"""
        SELECT DISTINCT ?rel ?ent1 ?ent2 ?ent2_str ?ent1_str ?rel_type ?branch ?arquivo_doc ?date ?title ?description ?creator ?publisher
        WHERE {{
            VALUES ?ent2 {{ {members} }}
            {{
                ?rel politiquices:ent2 ?ent2;
                     politiquices:ent1 ?ent1 . FILTER(?ent1=wd:{person})
                ?rel politiquices:ent1_str ?ent1_str;
                     politiquices:ent2_str ?ent2_str;
                     politiquices:url ?arquivo_doc;
                     politiquices:type ?rel_type. FILTER REGEX(?rel_type, '{rel_type}')
                ?arquivo_doc dc:title ?title;
                             dc:description ?description;
                             dc:creator ?creator;
                             dc:publisher ?publisher;
                             dc:date ?date; FILTER(YEAR(?date)>={start_year} && YEAR(?date)<={end_year})
                BIND("direct" AS ?branch)
            }}
              UNION
            {{
                ?rel politiquices:ent1 ?ent2;
                     politiquices:ent2 ?ent1 . FILTER(?ent1=wd:{person})
                ?rel politiquices:ent1_str ?ent1_str;
                     politiquices:ent2_str ?ent2_str;
                     politiquices:url ?arquivo_doc;
                     politiquices:type ?rel_type. FILTER REGEX(?rel_type, '{rel_type_inverted}')
                ?arquivo_doc dc:title ?title;
                             dc:description ?description;
                             dc:creator ?creator;
                             dc:publisher ?publisher;
                             dc:date ?date; FILTER(YEAR(?date)>={start_year} && YEAR(?date)<={end_year})
                BIND("inverted" AS ?branch)
            }}
        }}
        ORDER BY DESC(?date)
        """

    result = query_sparql(PREFIXES + "\n" + query, "politiquices")
    relationships = []
    for group in _group_bindings_by_rel(result["results"]["bindings"]):
        first = group[0]
        articles = sorted(
            (
                {
                    "arquivo_doc": x["arquivo_doc"]["value"],
                    "date": x["date"]["value"],
                    "title": x["title"]["value"],
                    "domain": x["creator"]["value"],
                    "original_url": x["publisher"]["value"],
                    "paragraph": x["description"]["value"],
                }
                for x in group
            ),
            key=lambda a: a["date"],
        )
        ent1_id = first["ent1"]["value"].split("/")[-1]
        ent2_id = first["ent2"]["value"].split("/")[-1]
        # Same "inverted" branch as get_relationship_between_party_and_person -- rel_type
        # is bound off the raw, un-aliased triple, so it still needs inverting to describe
        # the now-aliased ent1 (person) / ent2 (party member) ordering.
        rel_type_result = first["rel_type"]["value"]
        if first["branch"]["value"] == "inverted":
            rel_type_result = invert_relationship(rel_type_result)
        relationships.append(
            {
                "date": articles[0]["date"],
                "rel_type": rel_type_result,
                "ent1_id": ent1_id,
                "ent1_str": all_entities_info[ent1_id]["name"],
                "ent2_id": ent2_id,
                "ent2_str": all_entities_info[ent2_id]["name"],
                "ent1_img": all_entities_info[ent1_id]["image_url"],
                "ent2_img": all_entities_info[ent2_id]["image_url"],
                "articles": articles,
            }
        )

    relationships.sort(key=lambda r: r["date"], reverse=True)
    return relationships


@lru_cache(maxsize=50)
def get_relationship_between_parties(per_party_a, per_party_b, relation, start_year, end_year):
    rel_type, rel_type_inverted = _process_rel_type(relation)
    start_year, end_year = _checked_year(start_year), _checked_year(end_year)
    per_party_a, per_party_b = _values_body(per_party_a), _values_body(per_party_b)

    query = f"""
    SELECT DISTINCT ?rel ?person_party_a ?ent1_str ?person_party_b ?ent2_str ?arquivo_doc ?date ?creator ?publisher ?title ?description ?rel_type ?branch
    WHERE {{
      {{
        VALUES ?person_party_a {{ {per_party_a} }}
        VALUES ?person_party_b {{ {per_party_b} }}
      }}

      {{ ?rel politiquices:ent1 ?person_party_a;
              politiquices:ent2 ?person_party_b;
              politiquices:ent1_str ?ent1_str;
              politiquices:ent2_str ?ent2_str;
              {{
                SELECT ?rel ?rel_type ?branch ?arquivo_doc ?title ?description ?creator ?publisher ?date
                WHERE {{
                     ?rel politiquices:url ?arquivo_doc;
                          politiquices:type ?rel_type. FILTER REGEX(?rel_type, '{rel_type}')

                      ?arquivo_doc dc:title ?title;
                                   dc:description ?description;
                                   dc:creator ?creator;
                                   dc:publisher ?publisher;
                                   dc:date ?date;
                                   FILTER(YEAR(?date)>={start_year} && YEAR(?date)<={end_year})
                      BIND("direct" AS ?branch)
                }}
             }}
      }}

      UNION

      {{ ?rel politiquices:ent1 ?person_party_b;
              politiquices:ent2 ?person_party_a;
              politiquices:ent1_str ?ent1_str;
              politiquices:ent2_str ?ent2_str;
              {{
                SELECT ?rel ?rel_type ?branch ?arquivo_doc ?title ?description ?creator ?publisher ?date
                WHERE {{
                      ?rel politiquices:url ?arquivo_doc;
                           politiquices:type ?rel_type. FILTER REGEX(?rel_type, '{rel_type_inverted}')

                      ?arquivo_doc dc:title ?title;
                                   dc:description ?description;
                                   dc:creator ?creator;
                                   dc:publisher ?publisher;
                                   dc:date ?date;
                                   FILTER(YEAR(?date)>={start_year} && YEAR(?date)<={end_year})
                      BIND("inverted" AS ?branch)
                }}
              }}
      }}
    }}
    """

    result = query_sparql(PREFIXES + "\n" + query, "politiquices")
    relationships = []
    for group in _group_bindings_by_rel(result["results"]["bindings"]):
        first = group[0]
        articles = sorted(
            (
                {
                    "arquivo_doc": x["arquivo_doc"]["value"],
                    "date": x["date"]["value"],
                    "title": x["title"]["value"],
                    "domain": x["creator"]["value"],
                    "original_url": x["publisher"]["value"],
                    "paragraph": x["description"]["value"],
                }
                for x in group
            ),
            key=lambda a: a["date"],
        )
        ent1_id = first["person_party_a"]["value"].split("/")[-1]
        ent2_id = first["person_party_b"]["value"].split("/")[-1]
        # Same "inverted" branch as the party/person functions above -- rel_type is bound
        # off the raw triple's own type property, which in this branch describes
        # person_party_b's member verb person_party_a's member (the opposite of the
        # ent1_id/ent2_id ordering fixed above), so it needs inverting to match.
        rel_type_result = first["rel_type"]["value"]
        if first["branch"]["value"] == "inverted":
            rel_type_result = invert_relationship(rel_type_result)
        relationships.append(
            {
                "date": articles[0]["date"],
                "rel_type": rel_type_result,
                "ent1_id": ent1_id,
                "ent1_str": all_entities_info[ent1_id]["name"],
                "ent2_id": ent2_id,
                "ent2_str": all_entities_info[ent2_id]["name"],
                "ent1_img": all_entities_info[ent1_id]["image_url"],
                "ent2_img": all_entities_info[ent2_id]["image_url"],
                "articles": articles,
            }
        )

    # This query has no SPARQL-level ORDER BY (pre-existing, unrelated) -- sort here so the
    # now-visible relationship order (each relationship is its own card) isn't arbitrary.
    relationships.sort(key=lambda r: r["date"], reverse=True)
    return relationships


def get_timeline_personalities(
    wiki_ids: List[str], only_among_selected: bool, only_sentiment: bool, start_year: str, end_year: str
):
    values = _wiki_ids(wiki_ids)
    start_year, end_year = _checked_year(start_year), _checked_year(end_year)

    query = f"""
        PREFIX politiquices: <http://www.politiquices.pt/>
        PREFIX      rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        PREFIX        dc: <http://purl.org/dc/elements/1.1/>
        PREFIX       ns1: <http://xmlns.com/foaf/0.1/>
        PREFIX       ns2: <http://www.w3.org/2004/02/skos/core#>
        PREFIX        wd: <http://www.wikidata.org/entity/>
        PREFIX       wdt: <http://www.wikidata.org/prop/direct/>

        SELECT ?rel_type ?ent1 ?ent1_str ?ent2 ?ent2_str (MIN(?date) AS ?min_date) (SAMPLE(?score) AS ?rel_score)
        WHERE {{
                VALUES ?person {{{values}}}
                {{
                    {{ ?rel politiquices:ent1 ?person .}} UNION {{ ?rel politiquices:ent2 ?person .}}
                       ?rel politiquices:ent1 ?ent1;
                            politiquices:ent2 ?ent2;
                            politiquices:ent1_str ?ent1_str;
                            politiquices:ent2_str ?ent2_str;
                            politiquices:url ?arquivo_doc;
                            politiquices:type ?rel_type.
                       OPTIONAL {{ ?rel politiquices:score ?score . }}

                  ?arquivo_doc dc:date ?date . FILTER(YEAR(?date)>={start_year} && YEAR(?date)<={end_year})

            }}
        }}
        GROUP BY ?rel ?rel_type ?ent1 ?ent1_str ?ent2 ?ent2_str
        ORDER BY DESC(?min_date)
        """
    result = query_sparql(PREFIXES + "\n" + query, "politiquices")

    if only_among_selected and len(wiki_ids) > 1:
        # only consider triples where both 'ent1' and 'ent2' are part of wiki_ids
        new_bindings = []
        for r in result["results"]["bindings"]:
            ent1 = r["ent1"]["value"].split("/")[-1]
            ent2 = r["ent2"]["value"].split("/")[-1]
            if len({ent1, ent2}.intersection(set(wiki_ids))) != 2:
                continue
            new_bindings.append(r)
        result["results"]["bindings"] = new_bindings

    if only_sentiment:
        new_bindings = []
        for r in result["results"]["bindings"]:
            if r["rel_type"]["value"] == "other":
                continue
            new_bindings.append(r)
        result["results"]["bindings"] = new_bindings

    news = []
    for e in result["results"]["bindings"]:
        try:
            news.append(
                {
                    "date": e["min_date"]["value"].split("T")[0],
                    "ent1_id": e["ent1"]["value"].split("/")[-1],
                    "ent1_img": all_entities_info[e["ent1"]["value"].split("/")[-1]]["image_url"],
                    "ent1_str": e["ent1_str"]["value"],
                    "ent2_id": e["ent2"]["value"].split("/")[-1],
                    "ent2_img": all_entities_info[e["ent2"]["value"].split("/")[-1]]["image_url"],
                    "ent2_str": e["ent2_str"]["value"],
                    "rel_type": e["rel_type"]["value"],
                    # None for relationships built before the classifier score was added to the
                    # graph -- OPTIONAL in the query above, so ?rel_score is simply absent for them
                    "score": float(e["rel_score"]["value"]) if "rel_score" in e else None,
                }
            )
        except KeyError:
            print("KeyError", e)

    return news


def get_personalities_by_education(institution_wiki_id: str):
    query = f"""
    SELECT ?ent1 ?ent1_name ?entity_label
    (GROUP_CONCAT(DISTINCT ?image_url;separator=",") as ?images_url)
    WHERE {{
        ?ent1 wdt:P31 wd:Q5;
              rdfs:label ?ent1_name;
              p:P69 ?educatedAtStmnt.
        ?educatedAtStmnt ps:P69 wd:{institution_wiki_id} .
        wd:{institution_wiki_id} rdfs:label ?entity_label .
        OPTIONAL {{ ?ent1 wdt:P18 ?image_url. }}
        FILTER(LANG(?ent1_name) = "{LANG}")
        FILTER(LANG(?entity_label) = "{LANG}")
      }}
    GROUP BY ?ent1 ?ent1_name ?entity_label
    ORDER BY ASC(?ent1_name)
    """
    result = query_sparql(PREFIXES + "\n" + query, "wikidata")

    for r in result["results"]["bindings"]:
        if "images_url" not in r:
            r["image_url"] = {}
            r["image_url"]["type"] = "uri"
            r["image_url"]["value"] = NO_IMAGE
        else:
            if images := r["images_url"]["value"].split(","):
                r["image_url"] = r.pop("images_url")
                r["image_url"]["value"] = images[0]
            else:
                r["image_url"] = r.pop("images_url")

    return result["results"]["bindings"]


def get_personalities_by_occupation(occupation_wiki_id: str):
    query = f"""
    SELECT ?ent1 ?ent1_name ?entity_label
    (GROUP_CONCAT(DISTINCT ?image_url;separator=",") as ?images_url)
    WHERE {{
        ?ent1 wdt:P31 wd:Q5;
              rdfs:label ?ent1_name;
              p:P106 ?occupationStmnt .
        ?occupationStmnt ps:P106 wd:{occupation_wiki_id} .
        wd:{occupation_wiki_id} rdfs:label ?entity_label .
        OPTIONAL {{ ?ent1 wdt:P18 ?image_url. }}
        FILTER(LANG(?ent1_name) = "{LANG}")
        FILTER(LANG(?entity_label) = "{LANG}")
    }}
    GROUP BY ?ent1 ?ent1_name ?entity_label
    ORDER BY ASC(?ent1_name)
    """
    result = query_sparql(PREFIXES + "\n" + query, "wikidata")

    for r in result["results"]["bindings"]:
        if "images_url" not in r:
            r["image_url"] = {}
            r["image_url"]["type"] = "uri"
            r["image_url"]["value"] = NO_IMAGE
        else:
            if images := r["images_url"]["value"].split(","):
                r["image_url"] = r.pop("images_url")
                r["image_url"]["value"] = images[0]
            else:
                r["image_url"] = r.pop("images_url")

    return result["results"]["bindings"]


def get_personalities_by_public_office(public_office: str):
    query = f"""
    SELECT ?ent1 ?ent1_name
    (GROUP_CONCAT(DISTINCT ?image_url;separator=",") as ?images_url)
    WHERE {{
        ?ent1 wdt:P31 wd:Q5;
              rdfs:label ?ent1_name;
              p:P39 ?positionStmnt .
        ?positionStmnt ps:P39 wd:{public_office} .
        OPTIONAL {{ ?ent1 wdt:P18 ?image_url. }}
        FILTER(LANG(?ent1_name) = "{LANG}")
    }}
    GROUP BY ?ent1 ?ent1_name
    ORDER BY ASC(?ent1_name)
    """
    result = query_sparql(PREFIXES + "\n" + query, "wikidata")

    for r in result["results"]["bindings"]:
        if "images_url" not in r:
            r["image_url"] = {}
            r["image_url"]["type"] = "uri"
            r["image_url"]["value"] = NO_IMAGE
        else:
            if images := r["images_url"]["value"].split(","):
                r["image_url"] = r.pop("images_url")
                r["image_url"]["value"] = images[0]
            else:
                r["image_url"] = r.pop("images_url")

    return result["results"]["bindings"]


def get_personalities_by_assembly(parliamentary_term: str):
    # get all other members in politiquices of part of the same assembly/parliament
    # example of an assembly/parliament in Wikidata: https://www.wikidata.org/wiki/Q71014092
    query = f"""
    SELECT DISTINCT ?ent1 ?ent1_name
    (GROUP_CONCAT(DISTINCT ?image_url;separator=",") as ?images_url)
    WHERE {{
        ?ent1 wdt:P31 wd:Q5;
              wdt:P27 wd:Q45;
              p:P39 ?officeStmnt;
              rdfs:label ?ent1_name . FILTER(LANG(?ent1_name) = "{LANG}")
        ?officeStmnt pq:P2937 wd:{parliamentary_term}.
        OPTIONAL {{ ?ent1 wdt:P18 ?image_url. }}
    }}
    GROUP BY ?ent1 ?ent1_name
    ORDER BY ASC(?ent1_name)
    """

    result = query_sparql(PREFIXES + "\n" + query, "wikidata")

    for r in result["results"]["bindings"]:
        if "images_url" not in r:
            r["image_url"] = {}
            r["image_url"]["type"] = "uri"
            r["image_url"]["value"] = NO_IMAGE
        else:
            if images := r["images_url"]["value"].split(","):
                r["image_url"] = r.pop("images_url")
                r["image_url"]["value"] = images[0]
            else:
                r["image_url"] = r.pop("images_url")

    return result["results"]["bindings"]


def get_personalities_by_government(legislature: str):
    # get all other members of a government in politiquices part of the same government
    # example of a government in WikiData: https://www.wikidata.org/wiki/Q71014092
    query = f"""
    SELECT DISTINCT ?ent1 ?ent1_name
    (GROUP_CONCAT(DISTINCT ?image_url;separator=",") as ?images_url)
    WHERE {{
        ?ent1 wdt:P31 wd:Q5;
                wdt:P27 wd:Q45;
                p:P39 ?officeStmnt;
                rdfs:label ?ent1_name . FILTER(LANG(?ent1_name) = "{LANG}")
        ?officeStmnt pq:P5054 wd:{legislature}.
        OPTIONAL {{ ?ent1 wdt:P18 ?image_url. }}
    }}
    GROUP BY ?ent1 ?ent1_name
    ORDER BY ASC(?ent1_name)
    """
    result = query_sparql(PREFIXES + "\n" + query, "wikidata")

    for r in result["results"]["bindings"]:
        if "images_url" not in r:
            r["image_url"] = {}
            r["image_url"]["type"] = "uri"
            r["image_url"]["value"] = NO_IMAGE
        else:
            if images := r["images_url"]["value"].split(","):
                r["image_url"] = r.pop("images_url")
                r["image_url"]["value"] = images[0]
            else:
                r["image_url"] = r.pop("images_url")

    return result["results"]["bindings"]


def get_personalities_by_party(political_party: str):
    query = f"""
    SELECT DISTINCT ?ent1 ?ent1_name
    (GROUP_CONCAT(DISTINCT ?image_url;separator=",") as ?images_url)
    WHERE {{
        ?ent1 wdt:P31 wd:Q5;
              wdt:P102 wd:{political_party};
              rdfs:label ?ent1_name . FILTER(LANG(?ent1_name) = "{LANG}")
        OPTIONAL {{ ?ent1 wdt:P18 ?image_url. }}
    }}
    GROUP BY ?ent1 ?ent1_name
    ORDER BY ASC(?ent1_name)
    """

    result = query_sparql(PREFIXES + "\n" + query, "wikidata")

    for r in result["results"]["bindings"]:
        if "images_url" not in r:
            r["image_url"] = {}
            r["image_url"]["type"] = "uri"
            r["image_url"]["value"] = NO_IMAGE
        else:
            if images := r["images_url"]["value"].split(","):
                r["image_url"] = r.pop("images_url")
                r["image_url"]["value"] = images[0]
            else:
                r["image_url"] = r.pop("images_url")

    return result["results"]["bindings"]


def get_total_relationships_count() -> int:
    query = """
        SELECT (COUNT(?rel) AS ?total)
        WHERE {
            ?rel politiquices:url ?arquivo_doc .
        }
        """
    results = query_sparql(PREFIXES + "\n" + query, "politiquices")
    return int(results["results"]["bindings"][0]["total"]["value"])


def get_all_relationships_paginated(offset: int = 0, limit: int = 20) -> list:
    query = f"""
        SELECT ?arquivo_doc ?date ?creator ?publisher ?title ?description ?rel_type ?ent1 ?ent1_str ?ent2 ?ent2_str
        WHERE {{
            ?rel politiquices:url ?arquivo_doc ;
                 politiquices:type ?rel_type ;
                 politiquices:ent1 ?ent1 ;
                 politiquices:ent2 ?ent2 ;
                 politiquices:ent1_str ?ent1_str ;
                 politiquices:ent2_str ?ent2_str .
            ?arquivo_doc dc:title ?title ;
                         dc:description ?description ;
                         dc:creator ?creator ;
                         dc:publisher ?publisher ;
                         dc:date ?date .
        }}
        ORDER BY ?arquivo_doc
        LIMIT {limit}
        OFFSET {offset}
        """
    results = query_sparql(PREFIXES + "\n" + query, "politiquices")
    return results["results"]["bindings"]


def get_relationship_by_url(url: str) -> list:
    query = f"""
        SELECT ?arquivo_doc ?date ?creator ?publisher ?title ?description ?rel_type ?ent1 ?ent1_str ?ent2 ?ent2_str
        WHERE {{
            BIND(<{url}> AS ?arquivo_doc)
            ?rel politiquices:url ?arquivo_doc ;
                 politiquices:type ?rel_type ;
                 politiquices:ent1 ?ent1 ;
                 politiquices:ent2 ?ent2 ;
                 politiquices:ent1_str ?ent1_str ;
                 politiquices:ent2_str ?ent2_str .
            ?arquivo_doc dc:title ?title ;
                         dc:description ?description ;
                         dc:creator ?creator ;
                         dc:publisher ?publisher ;
                         dc:date ?date .
        }}
        """
    results = query_sparql(PREFIXES + "\n" + query, "politiquices")
    return results["results"]["bindings"]


def _sleep_with_jitter(base_seconds, jitter=5):
    sleep(base_seconds + randint(0, jitter))


def query_sparql(query, endpoint, max_retries=5):
    if endpoint == "wikidata":
        endpoint_url = wikidata_endpoint
    else:
        endpoint_url = politiquices_endpoint
    user_agent = f"Python/{sys.version_info[0]}.{sys.version_info[1]}"
    sparql = SPARQLWrapper(endpoint_url, agent=user_agent)
    sparql.setQuery(query)
    sparql.setReturnFormat(JSON)
    for attempt in range(max_retries):
        try:
            return sparql.query().convert()
        except urllib.error.HTTPError as e:
            if e.code == 429:
                retry_after = int(e.headers.get("Retry-After", 60))
                print(f"Rate limited (429). Waiting {retry_after}s before retry {attempt + 1}/{max_retries}...")
                _sleep_with_jitter(retry_after)
            else:
                raise
        except urllib.error.URLError as e:
            wait = 30 * (2**attempt)
            print(f"Network error ({e.reason}). Waiting {wait}s before retry {attempt + 1}/{max_retries}...")
            sleep(wait)
    raise RuntimeError(f"SPARQL query failed after {max_retries} retries")
