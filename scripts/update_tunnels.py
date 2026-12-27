
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
import xml.etree.ElementTree as ET

import requests


DATEX_URL = (
    "https://datex-server-get-v3-1.atlas.vegvesen.no/"
    "datexapi/GetSituation/pullsnapshotdata?srsName=EPSG:4326"
)

TUNNELS = [
    {"name": "Operatunnelen", "aliases": ["Operatunnelen"]},
    {"name": "Oslofjordtunnelen", "aliases": ["Oslofjordtunnelen"]},
    {"name": "Nordbytunnelen", "aliases": ["Nordbytunnelen"]},
    {"name": "Nøstvettunnelen", "aliases": ["Nøstvettunnelen"]},
]


def local_name(tag):
    return str(tag).rsplit("}", 1)[-1].split(":")[-1].lower()


def clean(value):
    return " ".join((value or "").split())


def normalized(value):
    return clean(value).casefold()


def element_text(element):
    return clean(" ".join(element.itertext()))


def get_values(element, names):
    found = []
    for node in element.iter():
        if local_name(node.tag) in names:
            value = element_text(node)
            if value and value not in found:
                found.append(value)
    return found


def get_first(element, names):
    values = get_values(element, names)
    return values[0] if values else ""


def get_attribute(element, name):
    for key, value in element.attrib.items():
        if local_name(key) == name.lower():
            return value
    return ""


def parse_datetime(value):
    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def validity_phase(record, now):
    status = normalized(
        get_first(record, {"validitystatus"})
    )

    start_text = get_first(
        record, {"overallstarttime"}
    )
    end_text = get_first(
        record, {"overallendtime"}
    )

    start = parse_datetime(start_text)
    end = parse_datetime(end_text)

    if status == "suspended":
        return "inactive", start_text, end_text

    if status == "planned":
        return "planned", start_text, end_text

    if status == "active":
        return "active", start_text, end_text

    if status == "definedbyvaliditytimespec":
        if start and now < start:
            return "planned", start_text, end_text

        if end and now > end:
            return "expired", start_text, end_text

        if start and start <= now:
            return "active", start_text, end_text

        return "unknown", start_text, end_text

    if start and now < start:
        return "planned", start_text, end_text

    if end and now > end:
        return "expired", start_text, end_text

    return "unknown", start_text, end_text


def record_summary(record, kind):
    comments = get_values(record, {"comment"})

    if comments:
        return clean(" ".join(comments))[:350]

    management = get_first(
        record,
        {"roadorcarriagewayorlanemanagementtype"}
    )

    management_labels = {
        "roadclosed": "Vegen er stengt.",
        "carriagewayclosures": "Stengt kjørebane.",
        "laneclosures": "Stengte kjørefelt.",
        "contraflow": "Toveis trafikk i ett løp.",
        "narrowlanes": "Reduserte kjørefelt.",
        "overnightclosures": "Nattestenging er registrert.",
        "intermittentshorttermclosures": "Kortvarige stenginger.",
    }

    if management.lower() in management_labels:
        return management_labels[management.lower()]

    labels = {
        "maintenanceworks": "Veiarbeid eller vedlikehold.",
        "constructionworks": "Anleggsarbeid.",
        "speedmanagement": "Fartsregulering.",
        "vehicleobstruction": "Hindring eller stanset kjøretøy.",
        "accident": "Trafikkulykke.",
        "roadorcarriagewayorlanemanagement": "Trafikkregulering.",
    }

    return labels.get(kind.lower(), "Trafikkmelding registrert.")


def is_roadwork(kind, summary):
    text = normalized(summary)

    return (
        kind.lower() in {"maintenanceworks", "constructionworks"}
        or "veiarbeid" in text
        or "vedlikehold" in text
        or "anleggsarbeid" in text
    )


def is_full_closure(record, kind, summary):
    management = normalized(
        get_first(
            record,
            {"roadorcarriagewayorlanemanagementtype"}
        )
    )

    if management == "roadclosed":
        return True

    text = normalized(summary)

    if "ikke stengt" in text:
        return False

    closure_phrases = [
        "vegen er stengt",
        "veien er stengt",
        "tunnelen er stengt",
        "helt stengt",
        "road closed",
    ]

    if any(phrase in text for phrase in closure_phrases):
        return True

    return False


def make_record_info(record, now):
    kind = get_attribute(record, "type")

    if ":" in kind:
        kind = kind.rsplit(":", 1)[-1]

    phase, start, end = validity_phase(record, now)
    summary = record_summary(record, kind)

    return {
        "type": kind or "Ukjent",
        "summary": summary,
        "phase": phase,
        "startTime": start or None,
        "endTime": end or None,
        "isRoadwork": is_roadwork(kind, summary),
        "isClosure": is_full_closure(record, kind, summary),
        "recordId": get_attribute(record, "id"),
        "version": get_attribute(record, "version"),
    }


def find_tunnel_records(tunnel, situations, now):
    aliases = [normalized(a) for a in tunnel["aliases"]]
    found = {}
    matched_situation = False

    for situation in situations:
        situation_text = normalized(element_text(situation))

        if not any(alias in situation_text for alias in aliases):
            continue

        matched_situation = True

        records = [
            node for node in situation.iter()
            if local_name(node.tag) == "situationrecord"
        ]

        # Prefer records that themselves mention the tunnel.
        # If the name only exists at situation level, use its
        # associated records instead.
        direct_matches = [
            record for record in records
            if any(
                alias in normalized(element_text(record))
                for alias in aliases
            )
        ]

        selected = direct_matches if direct_matches else records

        for record in selected:
            info = make_record_info(record, now)

            key = (
                info["recordId"],
                info["version"],
            )

            if not info["recordId"]:
                key = (
                    info["type"],
                    info["summary"],
                    info["startTime"],
                    info["endTime"],
                )

            found[key] = info

    return matched_situation, list(found.values())


def build_tunnel_status(tunnel, situations, now):
    matched, records = find_tunnel_records(
        tunnel, situations, now
    )

    usable = [
        r for r in records
        if r["phase"] in {"active", "planned"}
    ]

    closures = [
        r for r in usable
        if r["phase"] == "active" and r["isClosure"]
    ]

    active_works = [
        r for r in usable
        if r["phase"] == "active" and r["isRoadwork"]
    ]

    planned_works = [
        r for r in usable
        if r["phase"] == "planned" and r["isRoadwork"]
    ]

    if not matched or not records:
        state = "unknown"
        note = (
            "Ingen sikker tunnelmelding ble funnet. "
            "Tunnelkoblingen må kontrolleres."
        )

    elif closures:
        state = "closed"
        note = "Aktiv DATEX-melding viser full stenging."

    elif usable and all(
        r["phase"] == "unknown" for r in usable
    ):
        state = "unknown"
        note = "Hendelsen har ikke en gyldig tidsstatus."

    elif records and not usable and all(
        r["phase"] in {"unknown"} for r in records
    ):
        state = "unknown"
        note = "Gyldigheten til trafikkmeldingen er ukjent."

    else:
        state = "open"

        if active_works:
            note = (
                "Veiarbeid eller vedlikehold er registrert. "
                "Ingen full stenging er identifisert."
            )
        else:
            note = (
                "Ingen aktiv full stengingsmelding er funnet. "
                "Åpen betyr her at DATEX ikke melder full stenging."
            )

    return {
        "id": tunnel["name"],
        "name": tunnel["name"],
        "state": state,
        "label": {
            "open": "Åpen",
            "closed": "Stengt",
            "unknown": "Ukjent",
        }[state],
        "note": note,
        "activeWorks": active_works[:3],
        "plannedWorks": planned_works[:5],
    }


def main():
    username = os.environ.get("DATEX_USERNAME", "").strip()
    password = os.environ.get("DATEX_PASSWORD", "")

    if not username or not password:
        raise RuntimeError(
            "DATEX_USERNAME eller DATEX_PASSWORD mangler."
        )

    print("Henter DATEX II 3.1 ...")

    response = requests.get(
        DATEX_URL,
        auth=(username, password),
        timeout=(20, 120),
    )

    print("HTTP-status:", response.status_code)
    response.raise_for_status()

    root = ET.fromstring(response.content)

    situations = [
        node for node in root.iter()
        if local_name(node.tag) == "situation"
    ]

    print("Antall trafikkhendelser:", len(situations))

    now = datetime.now(timezone.utc)

    tunnels = [
        build_tunnel_status(tunnel, situations, now)
        for tunnel in TUNNELS
    ]

    output = {
        "source": "Statens vegvesen – DATEX II 3.1",
        "dataStatus": "ok",
        "fetchedAt": now.isoformat(),
        "matchingMethod": "Tunnelnavn i DATEX-hendelser",
        "situationCount": len(situations),
        "tunnels": tunnels,
    }

    Path("tunnel-status.json").write_text(
        json.dumps(output, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print("Statusfil opprettet.")

    for tunnel in tunnels:
        print(
            tunnel["name"],
            "->",
            tunnel["label"],
            "| planlagt arbeid:",
            len(tunnel["plannedWorks"]),
        )


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("FEIL:", error, file=sys.stderr)
        sys.exit(1)
