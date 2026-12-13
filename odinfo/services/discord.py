import requests

from odinfo.timeutils import current_od_time

DESCRIPTION_LIMIT = 4096
CONTENT_LIMIT = 2000
FIELD_LIMIT = 25
USERNAME = 'OD Info'


def _post(url: str, payload: dict) -> None:
    response = requests.post(url, json={'username': USERNAME, **payload})
    response.raise_for_status()


def send_embed(url: str, title: str, description: str, color: int, fields: tuple[tuple[str, str, bool], ...] = ()) -> None:
    """Post one embed to the Discord webhook at the URL, stamped with the current time.

    Each field is a (name, value, inline) triple, and inline fields sit side by side."""
    if len(description) > DESCRIPTION_LIMIT:
        raise ValueError(f'A Discord embed description holds {DESCRIPTION_LIMIT} characters at most, '
                         f'this one has {len(description)}')
    if len(fields) > FIELD_LIMIT:
        raise ValueError(f'A Discord embed holds {FIELD_LIMIT} fields at most, this one has {len(fields)}')
    embed = {'title': title, 'color': color, 'timestamp': f'{current_od_time().isoformat()}Z',
             'fields': [{'name': name, 'value': value, 'inline': inline} for name, value, inline in fields]}
    if description:
        embed['description'] = description
    _post(url, {'embeds': [embed]})


def send_text(url: str, content: str) -> None:
    """Post a plain message to the Discord webhook at the URL."""
    if len(content) > CONTENT_LIMIT:
        raise ValueError(f'A Discord message holds {CONTENT_LIMIT} characters at most, '
                         f'this one has {len(content)}')
    _post(url, {'content': content})
