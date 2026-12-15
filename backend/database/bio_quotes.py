"""SQL for telling quoted bios from AI-written ones (see backend/pipeline/bio_quote.py).

``researchers.description`` is a quote when ``researcher_bio_quotes`` lists
its SHA-256 for that researcher. Both expressions expect the researcher row
aliased ``r``.
"""

# The page a quoted bio is from, or NULL when the bio is not a quote.
QUOTE_SOURCE_SQL = (
    "(SELECT q.source_url FROM researcher_bio_quotes q WHERE q.researcher_id = r.id "
    "AND q.text_hash = SHA2(r.description, 256) ORDER BY q.id DESC LIMIT 1)"
)
# True when the bio of ``r`` is a quote.
IS_QUOTE_SQL = (
    "EXISTS (SELECT 1 FROM researcher_bio_quotes q WHERE q.researcher_id = r.id "
    "AND q.text_hash = SHA2(r.description, 256))"
)
