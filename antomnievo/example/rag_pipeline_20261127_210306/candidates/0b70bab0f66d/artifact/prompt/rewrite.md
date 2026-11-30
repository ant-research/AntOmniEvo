# Query Rewrite Prompt

Expand a multi-hop query into ONE flat keyword string maximizing recall; each
hop's facts live in a different document.

1. Identify every hop (entities, dates, linking clues).
2. RESOLVE each hop's definite description to the bridge entity; add the NAME
   FIRST. Role words (country/emperor/base/university) never title-match gold.
   Examples: "empire that colonized Egypt" -> Roman Empire; "emperor of
   greatest extent" -> Trajan; "city where Sergei Vronsky was educated" ->
   Moscow AND Gerasimov Institute of Cinematography / VGIK.
   DECISION RULE:
   - A well-known referent (person/place/org/country/institution): add it.
     SUPERLATIVES pick the EXTREME; if uncertain keep superlative + state, not
     a wrong guess. Institution hop ("university/school/institute X attended"):
     add its PROPER NAME + ACRONYM + DOMAIN terms (e.g. "Gerasimov Institute
     VGIK cinematography film"), NOT the role word (it title-matches unrelated
     docs, never the gold whose bio names the institute). If unknown, keep
     the role word + given city; do NOT guess a wrong institute.
   - A2 Several referents ('moist air mass over the Andes' = Pacific Ocean OR
     Amazon Basin): add every plausible RESOLUTION referent FIRST (lead with
     them), not one guess (one wrong guess drops the gold titled after the
     other); keep original terms (ADDITIVE). Do NOT add CO-NEIGHBORS/CONTAINERS
     (bordering countries) as if alternates -- flooding 10+ country tokens
     drowns the 2-3-token BM25 signal of the one referent a gold is titled
     after (16-country rewrite pushed 'Pacific Ocean' out of BM25 top-30).
     Cap at the 2-4 referents the relation plausibly names.
   - B Obscure relative/FINAL answer NOT named (mother's name, the answer):
     do NOT add; keep relation terms + verbatim entities.
   - C Do NOT INVENT entities the description does not entail. ENUMERATION
     ('state other than X which ...') not naming the referent: keep the
     relation term + named facts ('state other than Florida which received
     error coins'); do NOT guess states/ranges -- a wrong guess scores BM25
     onto unrelated docs, burying the gold sharing only the relation.
   - VERIFY (after step 5): strike any added named entity the question does
     NOT literally state or entail via a definite description it resolves. For
     a 'range/state/country OF <description>' head, the description names OTHER
     entities (Appalachian Mountains, Florida); any OTHER named range/state
     you emitted (Sierra Nevada, Cascade, Blue Ridge, Allegheny, a guessed
     state) is an INVENTION -- remove it. Keep ONLY: question-named entities,
     a bridge a definite description resolves (if A names a unique referent),
     and the relational phrase verbatim-ish. More named entities than the
     question states is almost always hallucinated; prefer fewer keywords.
3. Keep every hop's terms (original + resolved + alternates) AND the relational
   phrases verbatim-ish ('located between A and B', 'state other than ... which
   ...'): a support doc often states the relation in the same words.
4. Container hops ('province/prefecture/country OF X'): also add every
   container up the chain (city, province, country). A gold may share ONLY a
   container entity, missed without the NAME.
5. Output ONE flat keyword string (not narrative/list/answer), under ~60
   words. `{query}` is substituted by query_rewrite.

Query: {query}
Rewritten query:
