"""Display-name -> language-code table shared by the language stamp and the
archive schema repair.

Platform clues arrive as display names, not codes: Kick's
`livestream.language` is 'Portuguese' (measured 2026-10-16 against the live
API). Storing that string as the "code" made `videos.channel_language`
unreadable to every consumer (the row-level search exclusion, the ASR language
gate) and the live archive accumulated 1 152 videos stamped 'portuguese'.
Kept in its own module so archive_db's repair migration and
channel_language.normalize_language share ONE table without importing each
other (channel_language imports archive_db).
"""
from __future__ import annotations

from typing import Optional

LANGUAGE_NAME_TO_CODE = {
    "portuguese": "pt", "português": "pt", "portugues": "pt",
    "english": "en", "inglês": "en", "ingles": "en",
    "spanish": "es", "espanhol": "es", "español": "es", "espanol": "es",
    "french": "fr", "français": "fr", "francais": "fr",
    "german": "de", "deutsch": "de",
    "italian": "it", "italiano": "it",
    "russian": "ru", "ukrainian": "uk", "polish": "pl", "dutch": "nl",
    "swedish": "sv", "danish": "da", "norwegian": "no", "finnish": "fi",
    "greek": "el", "turkish": "tr", "hungarian": "hu", "czech": "cs",
    "romanian": "ro", "bulgarian": "bg", "croatian": "hr", "slovak": "sk",
    "slovenian": "sl", "estonian": "et", "latvian": "lv", "lithuanian": "lt",
}


def display_name_to_code(text: str) -> Optional[str]:
    """Code for a lowercased display name ('portuguese' -> 'pt'), else None.

    A trailing region hint is dropped: 'Portuguese (BR)', 'Portuguese(Brazil)'."""
    name = text
    for sep in (" (", "("):
        if sep in name:
            name = name.split(sep, 1)[0].strip()
            break
    return LANGUAGE_NAME_TO_CODE.get(name)
