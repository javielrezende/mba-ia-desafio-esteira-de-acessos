"""Corporate e-mail address (business rule 3), computed in code.

First name + last surname, lowercase, no accents, joined by a dot, at the
corporate domain: "Carla Mendes" -> "carla.mendes@nimbus.dev".
"""

import re
import unicodedata

from env import EMAIL_DOMAIN


def _ascii_letters(word: str) -> str:
    decomposed = unicodedata.normalize("NFKD", word.casefold())
    without_accents = "".join(c for c in decomposed if not unicodedata.combining(c))
    return re.sub(r"[^a-z]", "", without_accents)


def build_email(full_name: str) -> str:
    """E-mail of a person from the full name.

    Raises:
        ValueError: the name does not have at least a first name and a surname.
    """
    words = [w for w in (_ascii_letters(part) for part in full_name.split()) if w]
    if len(words) < 2:
        raise ValueError(f"full name with first name and surname required, got '{full_name}'")
    return f"{words[0]}.{words[-1]}@{EMAIL_DOMAIN}"
