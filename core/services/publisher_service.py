import logging
import re
from urllib.parse import quote

import requests

from . import _llm

logger = logging.getLogger(__name__)

BIG_5_PUBLISHERS = [
    "Penguin Random House",
    "Hachette Livre",
    "HarperCollins",
    "Macmillan Publishers",
    "Simon & Schuster",
]


# Well-known Big 5 imprints, matched on the lowercased publisher name. The Wikipedia + LLM research misses
# many of these (Orbit, Doubleday, Bantam, Tor, Basic Books...), which made mainstream readers score as
# Small Press Supporters. Patterns are word-anchored; ambiguous short names carry a qualifier ("ace books");
# a trailing "*" drops the end anchor so "harper*" also covers HarperCollins and HarperPerennial.
KNOWN_BIG5_IMPRINTS = {
    "Penguin Random House": [
        "penguin",
        "random house",
        "vintage",
        "knopf",
        "doubleday",
        "bantam",
        "ballantine",
        "del rey",
        "crown publish",
        "viking",
        "riverhead",
        "putnam",
        "berkley",
        "dutton",
        "ace books",
        "hamish hamilton",
        "jonathan cape",
        "chatto",
        "harvill",
        "bodley head",
        "ebury",
        "transworld",
        "hutchinson",
        "puffin",
        "ladybird",
        "anchor books",
        "pantheon",
        "schocken",
        "everyman's library",
        "modern library",
        "delacorte",
        "dial press",
        "dial books",
        "harmony books",
        "arrow books",
        "corgi",
        "fawcett",
        "signet",
        "plume",
        "tarcher",
        "portfolio",
        "allen lane",
        "particular books",
        "fig tree",
        "michael joseph",
    ],
    "Hachette Livre": [
        "hachette",
        "orbit",
        "little, brown",
        "little brown",
        "grand central",
        "basic books",
        "hodder",
        "headline",
        "john murray",
        "quercus",
        "orion",
        "gollancz",
        "weidenfeld",
        "sceptre",
        "mulholland",
        "redhook",
        "yen press",
        "piatkus",
        "sphere books",
        "abacus",
        "virago",
        "octopus",
        "mitchell beazley",
        "riverrun",
        "seal press",
        "public affairs",
        "publicaffairs",
        "workman",
        "algonquin",
        "nation books",
        "bold type",
    ],
    "HarperCollins": [
        "harper*",
        "avon",
        "william morrow",
        "morrow",
        "ecco",
        "fourth estate",
        "4th estate",
        "voyager",
        "mira books",
        "harlequin",
        "thomas nelson",
        "zondervan",
        "mariner",
        "houghton mifflin",
        "collins",
        "hq books",
        "amistad",
        "dey street",
        "custom house",
        "katherine tegen",
        "greenwillow",
        "balzer",
    ],
    "Macmillan Publishers": [
        "macmillan",
        "tor",
        "tordotcom",
        "forge books",
        "tom doherty",
        "doherty associates",
        "st. martin",
        "st martin",
        "farrar",
        "picador",
        "henry holt",
        "holt paperbacks",
        "flatiron",
        "celadon",
        "minotaur",
        "pan books",
        "feiwel",
        "roaring brook",
        "square fish",
        "mantle",
        "bluebird",
        "swift press",
    ],
    "Simon & Schuster": [
        "simon & schuster",
        "simon and schuster",
        "scribner",
        "atria",
        "gallery books",
        "pocket books",
        "touchstone",
        "free press",
        "saga press",
        "emily bestler",
        "threshold editions",
        "s&s",
    ],
}
_KNOWN_IMPRINT_PATTERNS = [
    (
        re.compile(
            r"(?<![a-z0-9])" + re.escape(pattern.rstrip("*")) + ("" if pattern.endswith("*") else r"(?![a-z0-9])")
        ),
        parent,
    )
    for parent, patterns in KNOWN_BIG5_IMPRINTS.items()
    for pattern in patterns
]


def known_big5_parent(publisher_name: str):
    """Return the Big 5 parent if the name is a well-known imprint, else None."""
    name = (publisher_name or "").lower()
    for pattern, parent in _KNOWN_IMPRINT_PATTERNS:
        if pattern.search(name):
            return parent
    return None


def research_publisher_identity(publisher_name: str, session: requests.Session) -> dict:
    """Uses Wikipedia and an LLM to determine a publisher's parent company and mainstream status."""
    # retryable: the error was transient (quota, network, bad LLM output), so callers must not stamp the
    # publisher as checked. A missing Wikipedia page is a real answer and isn't retryable.
    findings = {
        "is_mainstream": False,
        "parent_company_name": None,
        "reasoning": None,
        "error": None,
        "retryable": False,
    }

    if parent := known_big5_parent(publisher_name):
        findings.update(is_mainstream=True, parent_company_name=parent, reasoning=f"Known {parent} imprint.")
        return findings

    if not _llm.is_configured():
        findings.update(error="No LLM provider API key configured.", retryable=True)
        return findings

    try:
        search_terms = [
            f"{publisher_name} (publisher)",
            f"{publisher_name} (imprint)",
            publisher_name,
        ]

        context_text = ""
        found_page_title = None
        wiki_unavailable = False

        for term in search_terms:
            encoded_name = quote(term, safe="")  # a "/" in a name would otherwise split the URL path
            wiki_api_url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{encoded_name}"
            res_wiki = session.get(wiki_api_url, timeout=10)

            if res_wiki.status_code == 429 or res_wiki.status_code >= 500:
                wiki_unavailable = True  # rate limit or outage: not evidence the page doesn't exist
            if res_wiki.status_code == 200:
                wiki_json = res_wiki.json()
                if "extract" in wiki_json and "may refer to" not in wiki_json["extract"].lower():
                    context_text = wiki_json["extract"]
                    found_page_title = wiki_json.get("title", term)
                    logger.info(f"Found Wikipedia page '{found_page_title}' for '{publisher_name}'")
                    break  # We found a good page, stop searching

        if not context_text:
            findings["error"] = f"Could not find a relevant Wikipedia page for '{publisher_name}'."
            findings["retryable"] = wiki_unavailable
            return findings

        prompt = f"""
        You are a publishing industry analyst. Your task is to analyze the provided text about a publisher and determine if it is a major publisher or an imprint of one of the "Big 5". The "Big 5" are: {', '.join(BIG_5_PUBLISHERS)}.

        I searched for the publisher "{publisher_name}", and the most relevant Wikipedia page found was for "{found_page_title}". The summary of this page is provided below. This text might describe the publisher directly, or it might describe its parent company.

        Here is the summary text:
        ---
        {context_text}
        ---

        Based ONLY on the text provided, answer the following. Your response MUST be in JSON format.
        1. "is_mainstream": Is the original publisher "{publisher_name}" (or its parent company described in the text) one of the Big 5 OR an imprint/division of one of them? (true/false)
        2. "parent_company_name": If a Big 5 parent company is mentioned in the text, what is its name? If it's independent or a parent itself, this should be null.
        3. "reasoning": Briefly explain your decision in one sentence, referencing the original publisher name.

        Example JSON response for "Viking Press":
        {{
            "is_mainstream": true,
            "parent_company_name": "Penguin Random House",
            "reasoning": "The text for Penguin Group (the parent) shows it is part of Penguin Random House, making the imprint Viking Press mainstream."
        }}

        JSON Response:
        """

        ai_findings = _llm.generate_json(prompt)
        if ai_findings is None:
            findings.update(error="LLM returned no parseable response.", retryable=True)
            return findings

        if "is_mainstream" in ai_findings:
            findings["is_mainstream"] = ai_findings["is_mainstream"]
        if "parent_company_name" in ai_findings:
            findings["parent_company_name"] = ai_findings["parent_company_name"]
        if "reasoning" in ai_findings:
            findings["reasoning"] = ai_findings["reasoning"]

    except Exception as e:
        findings.update(error=f"An unexpected error occurred: {e}", retryable=True)

    return findings


def research_and_update_publisher(publisher, session) -> str:
    """Research one publisher and save the result. Returns "updated", "no_page" or "retry".

    "retry" leaves the publisher untouched (not stamped as checked), so a quota or network
    failure doesn't hide it from the next run for PUBLISHER_CHECK_AGE_THRESHOLD_DAYS.
    """
    from django.utils import timezone

    from ..models import Author, Publisher

    findings = research_publisher_identity(publisher.name, session)
    if findings["error"] and findings.get("retryable"):
        logger.warning(f"Publisher research for '{publisher.name}' will be retried: {findings['error']}")
        return "retry"

    publisher.mainstream_last_checked = timezone.now()
    if findings["error"]:
        publisher.save(update_fields=["mainstream_last_checked"])
        return "no_page"

    publisher.is_mainstream = findings.get("is_mainstream") is True
    if parent_name := findings.get("parent_company_name"):
        parent_obj, _ = Publisher.objects.get_or_create(
            normalized_name=Author._normalize(parent_name),
            defaults={"name": parent_name, "is_mainstream": True},
        )
        if parent_obj.pk != publisher.pk:
            publisher.parent = parent_obj
    publisher.save()
    return "updated"
