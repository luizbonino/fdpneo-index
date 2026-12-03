"""What a DCAT source keeps (TASKS 12.4; design note sources §6).

The setting **Sources: what to keep** (``sources.selection``) is
``everything`` (the default) or ``filter``. With ``filter``, a dataset or
series is kept when one **rule** matches; the rules are data, so the index
knows no network's subject:

* ``theme``: IRIs of ``dcat:theme``;
* ``keyword``: words or phrases of ``dcat:keyword``, whole words, any case;
* ``text``: words or phrases in ``dct:title`` or ``dct:description``;
* ``publisher``: IRIs of ``dct:publisher``, or its ``foaf:name``;
* ``property`` with ``values``: any property, its values IRIs (or CURIEs)
  or text;
* ``catalog``: IRIs of catalogues: what lies below them is kept.

The network profile's ``sources.keep`` holds the rules for every source; a
source's own rules (its options) replace them. With ``filter`` and no rule
anywhere, everything is kept.

What is not a dataset follows: a distribution, data service or part is kept
with the dataset it belongs to, a catalogue record with its topic, and a
catalogue when something below it is kept or it still has links to follow.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from rdflib import Literal as RdfLiteral, URIRef
from rdflib.namespace import DCTERMS, FOAF

from fdpindex.rdf import DCAT3

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from rdflib import Graph

RuleKind = Literal["theme", "keyword", "text", "publisher", "catalog", "property"]
RULE_KINDS: tuple[RuleKind, ...] = ("theme", "keyword", "text", "publisher", "catalog", "property")
MAX_RULES = 50


class KeepRule(BaseModel):
    """One rule: exactly one of its kinds; ``property`` comes with ``values``."""

    model_config = ConfigDict(extra="forbid")

    theme: list[str] | None = Field(default=None, max_length=200)
    keyword: list[str] | None = Field(default=None, max_length=200)
    text: list[str] | None = Field(default=None, max_length=200)
    publisher: list[str] | None = Field(default=None, max_length=200)
    catalog: list[str] | None = Field(default=None, max_length=200)
    property: str | None = None
    values: list[str] | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _one_kind(self) -> KeepRule:
        kinds = [k for k in RULE_KINDS if getattr(self, k) is not None]
        if len(kinds) != 1:
            raise ValueError(f"a rule has exactly one of {', '.join(RULE_KINDS)}")
        if (self.property is None) != (self.values is None):
            raise ValueError("property and values come together")
        listed = self.values if self.property is not None else getattr(self, kinds[0])
        if not listed or not all(str(v).strip() for v in listed):
            raise ValueError(f"{kinds[0]}: give at least one value")
        return self


class SourceRules(BaseModel):
    """The network profile's ``sources`` section."""

    model_config = ConfigDict(extra="forbid")

    keep: list[KeepRule] = Field(
        default_factory=lambda: [],
        max_length=MAX_RULES,
        description="What a DCAT source keeps when the index filters (TASKS 12.4): "
        "a dataset is kept when one rule matches",
    )


def _phrase(text: str) -> re.Pattern[str]:
    words = [re.escape(w) for w in text.lower().split()]
    return re.compile(r"(?<!\w)" + r"\s+".join(words) + r"(?!\w)")


@dataclass(frozen=True)
class _Matcher:
    kind: RuleKind
    iris: frozenset[str] = frozenset()
    phrases: tuple[re.Pattern[str], ...] = ()
    names: frozenset[str] = frozenset()
    predicate: URIRef | None = None


@dataclass(frozen=True)
class Selection:
    """The rules a source is read with; ``key`` changes whenever they do."""

    matchers: tuple[_Matcher, ...]
    key: str

    @property
    def catalogs(self) -> frozenset[str]:
        return frozenset(i for m in self.matchers if m.kind == "catalog" for i in m.iris)

    def keeps(self, graph: Graph, subject: URIRef, *, below_catalog: bool) -> bool:
        """Whether a dataset or series is kept: one rule matches."""
        return any(self._match(m, graph, subject, below_catalog) for m in self.matchers)

    def _match(self, m: _Matcher, graph: Graph, subject: URIRef, below_catalog: bool) -> bool:
        if m.kind == "catalog":
            return below_catalog
        if m.kind == "theme":
            return any(str(o) in m.iris for o in graph.objects(subject, DCAT3.theme))
        if m.kind == "keyword":
            return _texts_match(graph.objects(subject, DCAT3.keyword), m.phrases)
        if m.kind == "text":
            values = [
                *graph.objects(subject, DCTERMS.title),
                *graph.objects(subject, DCTERMS.description),
            ]
            return _texts_match(values, m.phrases)
        if m.kind == "publisher":
            for publisher in graph.objects(subject, DCTERMS.publisher):
                if str(publisher) in m.iris:
                    return True
                names = {str(n).strip().lower() for n in graph.objects(publisher, FOAF.name)}
                if names & m.names:
                    return True
            return False
        assert m.predicate is not None
        for value in graph.objects(subject, m.predicate):
            if isinstance(value, RdfLiteral):
                if str(value).strip().lower() in m.names:
                    return True
            elif str(value) in m.iris:
                return True
        return False


def _texts_match(values: Any, phrases: Sequence[re.Pattern[str]]) -> bool:
    texts = [str(v).lower() for v in values if isinstance(v, RdfLiteral)]
    return any(p.search(t) for p in phrases for t in texts)


def _is_iri(value: str, expand: Callable[[str], str]) -> str | None:
    text = value.strip()
    if text.startswith(("http://", "https://", "urn:")):
        return text
    if ":" in text and " " not in text:
        try:
            return expand(text)
        except ValueError:
            return None
    return None


def build(rules: Sequence[KeepRule], expand: Callable[[str], str]) -> Selection | None:
    """The selection for ``rules``; None when there is none (everything is kept).

    ``expand`` turns CURIEs into IRIs (the network profile's prefixes);
    it raises ``ValueError`` for an unknown prefix.
    """
    if not rules:
        return None
    matchers: list[_Matcher] = []
    for rule in rules:
        if rule.property is not None:
            iris = {i for v in rule.values or [] if (i := _is_iri(v, expand))}
            texts = {v.strip().lower() for v in rule.values or [] if not _is_iri(v, expand)}
            matchers.append(
                _Matcher(
                    "property",
                    iris=frozenset(iris),
                    names=frozenset(texts),
                    predicate=URIRef(expand(rule.property)),
                )
            )
        elif rule.theme is not None:
            matchers.append(_Matcher("theme", iris=frozenset(expand(t) for t in rule.theme)))
        elif rule.catalog is not None:
            matchers.append(_Matcher("catalog", iris=frozenset(expand(c) for c in rule.catalog)))
        elif rule.keyword is not None:
            matchers.append(_Matcher("keyword", phrases=tuple(_phrase(k) for k in rule.keyword)))
        elif rule.text is not None:
            matchers.append(_Matcher("text", phrases=tuple(_phrase(t) for t in rule.text)))
        elif rule.publisher is not None:
            iris = {i for v in rule.publisher if (i := _is_iri(v, expand))}
            names = {v.strip().lower() for v in rule.publisher if not _is_iri(v, expand)}
            matchers.append(_Matcher("publisher", iris=frozenset(iris), names=frozenset(names)))
    payload = json.dumps([r.model_dump(exclude_none=True) for r in rules], sort_keys=True)
    return Selection(tuple(matchers), hashlib.sha256(payload.encode()).hexdigest()[:32])
