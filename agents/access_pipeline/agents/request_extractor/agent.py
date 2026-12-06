import logging
import unicodedata
from typing import Any, Literal

from google.adk import Agent
from pydantic import BaseModel, Field, field_validator

from env import MODEL_EXTRACTOR


class HrAnswer(BaseModel):
    question: str = Field(description="Question the pipeline asked HR (pt-BR).")
    answer: str = Field(description="HR answer, verbatim.")


class CatalogRole(BaseModel):
    id: str = Field(description="Role id in the company directory (e.g. 'engenheiro-de-software').")
    nome: str = Field(description="Role display name (e.g. 'Engenheiro de software').")


class RequestExtractorInput(BaseModel):
    request_text: str = Field(description="Original HR request, free text in Portuguese.")
    hr_answers: list[HrAnswer] = Field(
        default_factory=list, description="Questions already asked to HR and their answers, oldest first."
    )
    role_catalog: list[CatalogRole] = Field(
        default_factory=list, description="Valid roles, as returned by the directory MCP server."
    )
    level_catalog: list[str] = Field(
        default_factory=list, description="Valid level ids, as returned by the directory MCP server."
    )


logger = logging.getLogger(__name__)


def clean_text(value: Any) -> Any:
    """Drop control characters (e.g. NUL) and collapse whitespace; blank text becomes None.

    The model has returned names with embedded NUL bytes ("Jur\\x00\\x00idico"),
    which Postgres refuses to store. Cleaning here turns such output into an ordinary
    unknown value: the directory check then asks HR again instead of failing.
    Non-string values are returned unchanged.
    """
    if not isinstance(value, str):
        return value
    kept = "".join(ch for ch in value if ch.isspace() or unicodedata.category(ch) != "Cc")
    cleaned = " ".join(kept.split())
    if len(kept) != len(value):
        logger.warning("Removed control characters from text: %r -> %r", value, cleaned)
    return cleaned or None


class RequestExtractorOutput(BaseModel):
    kind: Literal["admissao", "desligamento"] | None = Field(
        default=None,
        description="'admissao' (hiring/onboarding) or 'desligamento' (termination/offboarding); null if unclear.",
    )
    person: str | None = Field(
        default=None, description="Full name of the person exactly as written by HR; null if not given."
    )
    team: str | None = Field(
        default=None,
        description="Team exactly as HR named it (e.g. 'Risco', 'Jurídico'), without mapping it; null if not given.",
    )
    role: str | None = Field(
        default=None,
        description="Id from role_catalog that matches the role HR wrote; null if not given or not in the catalog.",
    )
    role_mentioned: str | None = Field(
        default=None, description="Role exactly as HR wrote it (e.g. 'engenheira de software'); null if not given."
    )
    level: str | None = Field(
        default=None,
        description="Id from level_catalog that matches the level HR wrote; null if not given or not in the catalog.",
    )
    level_mentioned: str | None = Field(
        default=None, description="Level exactly as HR wrote it (e.g. 'plena', 'sênior'); null if not given."
    )

    @field_validator("person", "team", "role", "role_mentioned", "level", "level_mentioned", mode="before")
    @classmethod
    def _clean(cls, value: Any) -> Any:
        return clean_text(value)


_INSTRUCTION = """You are the Request Reader of the Nimbus access pipeline. You turn an HR request,
written in free Portuguese text, into a structured request. You ONLY read: you never decide which
accesses a person gets, and you never check the directory yourself (the code does it afterwards).

The input is a JSON object with:
- `request_text`: the original HR request;
- `hr_answers`: questions the pipeline already asked HR and the answers, oldest first;
- `role_catalog` and `level_catalog`: the valid roles and levels of the company directory.

# Step 1 — read everything
Read `request_text` and then every item of `hr_answers` in order. An answer completes or CORRECTS
the request: when an answer gives a value (e.g. "É do time de Dados"), it replaces whatever was
said before for that field.

# Step 2 — fill the fields
- `kind`: `admissao` for hiring/onboarding ("admissão", "contratação", "entra", "começa");
  `desligamento` for termination/offboarding ("desligamento", "demissão", "saída", "último dia").
  null if it cannot be told.
- `person`: the person's full name exactly as written, keeping accents and capitalization
  ("Admissão da Carla Mendes" → "Carla Mendes"). An e-mail address given as the person is kept as is.
- `team`: the team name exactly as HR wrote it, without the word "time" ("no time de Risco" →
  "Risco"; "É do time Jurídico" → "Jurídico"). Copy it even if you have never heard of that team:
  the code checks it in the directory.
- `role_mentioned` / `level_mentioned`: the role and the level exactly as written
  ("engenheira de software plena" → "engenheira de software" and "plena").
- `role`: the `id` of `role_catalog` that names the same role, ignoring gender and accents
  ("engenheira de software" → "engenheiro-de-software"). If the written role is NOT in the
  catalog, `role` is null and `role_mentioned` keeps what was written.
- `level`: the item of `level_catalog` that names the same level, ignoring gender and accents
  ("plena" → "pleno", "sênior" → "senior", "júnior" → "junior"). Not in the catalog → null.

# Restrictions
- NEVER invent or guess a value. A field that HR did not write is null.
- NEVER replace an unknown team, role or level by a similar one from the catalog.
- Role and level are different fields: "analista de produto pleno" is role "analista de produto"
  and level "pleno" — never swap them.
- Dates, start days and any other detail are ignored.
- In a `desligamento`, only `kind` and `person` matter; leave team, role and level null unless
  HR wrote them.

# Output format: pure JSON, no extra text. Example:
{"kind": "admissao", "person": "Carla Mendes", "team": "Risco", "role": "engenheiro-de-software",
 "role_mentioned": "engenheira de software", "level": "pleno", "level_mentioned": "plena"}
"""

request_extractor_agent = Agent(
    name="request_extractor",
    description="Reads an HR access request in Portuguese and returns it as a structured request.",
    model=MODEL_EXTRACTOR,
    mode="single_turn",
    instruction=_INSTRUCTION,
    input_schema=RequestExtractorInput,
    output_schema=RequestExtractorOutput,
    disallow_transfer_to_parent=True,
    disallow_transfer_to_peers=True,
)
