"""The embedding profile: everything that invalidates the index or the scores when it changes."""

MODEL = "microsoft/harrier-oss-v1-0.6b"
# Pinned: new weights under the same name would mix two vector spaces in one index.
REVISION = "f9b9dc8d367d443f2479d27aa5d8d2850c0774ee"
VECTOR_SIZE = 1024
CHUNK_CHARS = 1500
CHUNK_OVERLAP = 200
# The most text the model is ever given at once. 120,000 characters ran an M1 Pro out of GPU memory.
MAX_CHARS = 8000
INDEX = "harrier06_v1"  # The file the index is kept in. Give it a new name when the splitting code, the extraction code or its tables change.

# Queries carry an instruction, documents never do.
SEARCH_PREFIX = "Instruct: Given a question, retrieve notes or transcripts that answer it\nQuery: "
CODE_PREFIX = (
    "Instruct: Given a description of what some code should do, "
    "retrieve the documentation comment of code that does it\nQuery: "
)


def fingerprint() -> str:
    """Vectors made under one of these cannot be compared with vectors made under another."""
    return f"{MODEL} {REVISION} {VECTOR_SIZE} {CHUNK_CHARS} {CHUNK_OVERLAP} {MAX_CHARS}"
