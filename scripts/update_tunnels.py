"""Fetch and summarize DATEX II 3.1 tunnel-related situations.

The public status is deliberately phrased as "Ingen stenging meldt" rather
than a guaranteed statement that a tunnel is physically open: Situation data
is an event feed, not a direct tunnel-state sensor.
"""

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

UNKNOWN_LABEL = "Ukjent"
STATE_LABELS = {
    "open": "Ingen stenging meldt",
    "closed": "Stengt",
    "planned": "Planlagt stenging",
    "unknown": UNKNOWN_LABEL,
}


def local_name(tag):
    return str(tag).rsplit("}", 1)[-1].split(":")[-1].lower()


def clean(value):
    return " ".join(str(value or "").split())


def normalized(value):
    value = unicodedata.normalize("NFKD", clean(value)).casefold()
    return "".join(char for char in value if not unicodedata.combining(char))


def element_text(element):
    return clean(" ".join(element.itertext()))


def get_values(element, names):
    found = []
    wanted = {str(name).lower() for name in names}
    for node in element.iter():
        if local_name(node.tag) in wanted:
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
    except (TypeError, ValueError):
        return None


def validity_phase(record, now):
    """Return a conservative interpretation of DATEX validity.

    DATEX says active/planned override the time fields. For
    definedByValidityTimeSpec, this implementation handles a single overall
    interval. Repeating validPeriod/exceptionPeriod patterns are marked
    unknown rather than guessed.
    """
    status = normalized(get_first(record, {"validitystatus"}))
    start_text = get_first(record, {"overallstarttime"})
    end_text = get_first(record, {"overallendtime"})

    if status == "suspended":
        return "inactive", start_text, end_text, "Meldingen er suspendert."
    if status == "planned":
        return "planned", start_text, end_text, "Meldingen er planlagt."
    if status == "active":
        return "active", start_text, end_text, "Meldingen er aktiv."

    if status != "definedbyvaliditytimespec":
        return "unknown", start_text, end_text, "Ukjent validityStatus."

    specifications = [
        node for node in record.iter()
        if local_name(node.tag) == "validitytimespecification"
    ]
    if any(
        local_name(child.tag) in {"validperiod", "exceptionperiod"}
        for spec in specifications
        for child in spec.iter()
    ):
        return (
            "unknown",
            start_text,
            end_text,
            "Gjentakende gyldighetsperioder må vurderes særskilt.",
        )

    start = parse_datetime(start_text)
    end = parse_datetime(end_text)
    if not start:
        return "unknown", start_text, end_text, "Mangler gyldig starttid."
    if now < start:
        return "planned", start_text, end_text, "Gyldighetsperioden har ikke startet."
    if end and now >= end:
        return "expired", start_text, end_text, "Gyldighetsperioden er utløpt."
    return "active", start_text, end_text, "Innenfor gyldighetsperioden."


def record_summary(record, kind):
    comments = get_values(record, {"comment", "generalpubliccomment"})
    if comments:
        return clean(" ".join(comments))[:350]

    management = normalized(
        get_first(record, {"roadorcarriagewayorlanemanagementtype"})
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
    if management in management_labels:
        return management_labels[management]

    labels = {
        "maintenanceworks": "Veiarbeid eller vedlikehold.",
        "constructionworks": "Anleggsarbeid.",
        "speedmanagement": "Fartsregulering.",
        "vehicleobstruction": "Hindring eller stanset kjøretøy.",
        "accident": "Trafikkulykke.",
        "roadorcarriagewayorlanemanagement": "Trafikkregulering.",
    }
    return labels.get(normalized(kind), "Trafikkmelding registrert.")


def is_roadwork(kind, summary):
    text = normalized(summary)
    return (
        normalized(kind) in {"maintenanceworks", "constructionworks"}
        or "veiarbeid" in text
        or "vedlikehold" in text
        or "anleggsarbeid" in text
    )


def is_full_closure(record, kind, summary):
    management = normalized(
        get_first(record, {"roadorcarriagewayorlanemanagementtype"})
    )
    if management == "roadclosed":
        return True

    text = normalized(summary)
    negative_phrases = (
        "ikke stengt",
        "ikke helt stengt",
        "ikke stengt for trafikk",
    )
    if any(phrase in text for phrase in negative_phrases):
        return False

    closure_phrases = (
        "vegen er stengt",
        "veien er stengt",
        "tunnelen er stengt",
        "helt stengt",
        "stengt for all trafikk",
        "road closed",
    )
    return any(phrase in text for phrase in closure_phrases)


def make_record_info(record, now):
    kind = get_attribute(record, "type")
    if ":" in kind:
        kind = kind.rsplit(":", 1)[-1]

    phase, start, end, validity_note = validity_phase(record, now)
    summary = record_summary(record, kind)

    return {
        "type": kind or "Ukjent",
        "summary": summary,
        "phase": phase,
        "validityNote": validity_note,
        "startTime": start or None,
        "endTime": end or None,
        "versionTime": get_first(record, {"situationrecordversiontime"}) or None,
        "isRoadwork": is_roadwork(kind, summary),
        "isClosure": is_full_closure(record, kind, summary),
        "recordId": get_attribute(record, "id"),
        "version": get_attribute(record, "version"),
    }


def _version_number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


def is_newer_record(candidate, previous):
    candidate_time = parse_datetime(candidate.get("versionTime"))
    previous_time = parse_datetime(previous.get("versionTime"))

    if candidate_time and previous_time and candidate_time != previous_time:
        return candidate_time > previous_time
    if candidate_time and not previous_time:
        return True
    if previous_time and not candidate_time:
        return False
    return _version_number(candidate.get("version")) > _version_number(
        previous.get("version")
    )


def find_tunnel_records(tunnel, situations, now):
    aliases = [normalized(alias) for alias in tunnel["aliases"]]
    found = {}
    matched_situation = False
    context_only_match = False

    for situation in situations:
        situation_text = normalized(element_text(situation))
        if not any(alias in situation_text for alias in aliases):
            continue

        matched_situation = True
        records = [
            node for node in situation.iter()
            if local_name(node.tag) == "situationrecord"
        ]
        direct_matches = [
            record for record in records
            if any(alias in normalized(element_text(record)) for alias in aliases)
        ]

        # Do not attach every record in a situation to one tunnel just because
        # the tunnel name appeared somewhere else in the same situation.
        if not direct_matches:
            context_only_match = True
            continue

        for record in direct_matches:
            info = make_record_info(record, now)
            record_id = info["recordId"]
            if record_id:
                key = ("id", record_id)
                previous = found.get(key)
                if previous is None or is_newer_record(info, previous):
                    found[key] = info
            else:
                key = (
                    "fallback",
                    info["type"],
                    info["summary"],
                    info["startTime"],
                    info["endTime"],
                )
                found[key] = info

    records = list(found.values())
    records.sort(
        key=lambda item: parse_datetime(item.get("versionTime"))
        or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    return matched_situation, context_only_match, records


def build_tunnel_status(tunnel, situations, now):
    matched, context_only, records = find_tunnel_records(tunnel, situations, now)

    active_closures = [
        record for record in records
        if record["phase"] == "active" and record["isClosure"]
    ]
    planned_closures = [
        record for record in records
        if record["phase"] == "planned" and record["isClosure"]
    ]
    uncertain_closures = [
        record for record in records
        if record["phase"] == "unknown" and record["isClosure"]
    ]
    active_works = [
        record for record in records
        if record["phase"] == "active" and record["isRoadwork"]
    ]
    planned_works = [
        record for record in records
        if record["phase"] == "planned" and record["isRoadwork"]
    ]

    if not matched or not records:
        state = "unknown"
        note = (
            "Ingen sikker tunnelmelding ble funnet i DATEX. "
            "Tunnelkoblingen må kontrolleres mot kildedata."
        )
    elif active_closures:
        state = "closed"
        note = "Aktiv DATEX-melding viser full stenging."
    elif uncertain_closures or context_only:
        state = "unknown"
        note = (
            "En mulig tunnelmelding kan ikke knyttes sikkert til en gyldig "
            "tunnelstatus. Kontroller kildemeldingen."
        )
    elif planned_closures:
        state = "planned"
        note = "En fremtidig full stenging er registrert."
    elif not any(record["phase"] == "active" for record in records):
        state = "unknown"
        note = (
            "Det finnes tunnelrelaterte meldinger, men ingen aktiv melding "
            "som gir grunnlag for å fastslå at tunnelen ikke er meldt stengt."
        )
    else:
        state = "open"
        if active_works:
            note = (
                "Arbeid er registrert, men ingen aktiv full stenging er meldt. "
                "Dette er ikke en fysisk bekreftelse på at tunnelen er åpen."
            )
        elif matched and records:
            note = (
                "Tunnelrelaterte meldinger er funnet, men ingen aktiv full "
                "stenging er meldt."
            )
        else:
            note = (
                "Ingen full stengingsmelding er funnet i det ferske DATEX-"
                "øyeblikksbildet. Dette er ikke en fysisk bekreftelse på åpen tunnel."
            )

    return {
        "id": tunnel["name"],
        "name": tunnel["name"],
        "state": state,
        "label": STATE_LABELS[state],
        "note": note,
        "messages": records,
        "activeClosures": active_closures[:5],
        "plannedClosures": planned_closures[:5],
        "activeWorks": active_works[:3],
        "plannedWorks": planned_works[:5],
        "matchedSituation": matched,
        "contextOnlyMatch": context_only,
    }


def has_delivery_break(root):
    for node in root.iter():
        if local_name(node.tag) == "deliverybreak":
            value = normalized(element_text(node))
            if value in {"true", "1", "yes"}:
                return True

    # NPRA's 3.1 documentation describes this warning in the exchange
    # information. Check the XML text as a fallback in case it is represented
    # by a status/message rather than a Boolean element in a particular feed.
    for node in root.iter():
        name = local_name(node.tag)
        if name in {"exchangeinformation", "exchangestatus", "message", "description"}:
            value = normalized(element_text(node))
            compact_value = re.sub(r"[^a-z]", "", value)
            if re.search(r"\bdelivery break\b", value) or "deliverybreak" in compact_value:
                return True
    return False


def unknown_tunnel(tunnel, note):
    return {
        "id": tunnel["name"],
        "name": tunnel["name"],
        "state": "unknown",
        "label": UNKNOWN_LABEL,
        "note": note,
        "messages": [],
        "activeClosures": [],
        "plannedClosures": [],
        "activeWorks": [],
        "plannedWorks": [],
        "matchedSituation": False,
        "contextOnlyMatch": False,
    }


def main():
    username = os.environ.get("DATEX_USERNAME", "").strip()
    password = os.environ.get("DATEX_PASSWORD", "")
    if not username or not password:
        raise RuntimeError("DATEX_USERNAME eller DATEX_PASSWORD mangler.")

    print("Henter DATEX II 3.1 ...")
    response = requests.get(
        DATEX_URL,
        auth=(username, password),
        timeout=(20, 120),
    )
    print("HTTP-status:", response.status_code)
    response.raise_for_status()

    root = ET.fromstring(response.content)
    now = datetime.now(timezone.utc)
    delivery_break = has_delivery_break(root)

    situations = [
        node for node in root.iter()
        if local_name(node.tag) == "situation"
    ]
    print("Antall trafikkhendelser:", len(situations))

    if delivery_break:
        data_status = "delivery_break"
        tunnels = [
            unknown_tunnel(
                tunnel,
                "Vegvesenet har meldt leveringsavbrudd. DATEX-status kan være utdatert.",
            )
            for tunnel in TUNNELS
        ]
    else:
        data_status = "ok"
        tunnels = [
            build_tunnel_status(tunnel, situations, now)
            for tunnel in TUNNELS
        ]

    output = {
        "source": "Statens vegvesen – DATEX II 3.1",
        "dataStatus": data_status,
        "deliveryBreak": delivery_break,
        "fetchedAt": now.isoformat(),
        "sourceGeneratedAt": get_first(root, {"messagegenerationtimestamp"}) or None,
        "matchingMethod": "Tunnelnavn i individuelle situationRecord-elementer",
        "situationCount": len(situations),
        "tunnels": tunnels,
    }

    Path("tunnel-status.json").write_text(
        json.dumps(output, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print("Statusfil opprettet. DATEX-status:", data_status)
    for tunnel in tunnels:
        print(
            tunnel["name"],
            "->",
            tunnel["label"],
            "| aktive stenginger:", len(tunnel["activeClosures"]),
            "| planlagte stenginger:", len(tunnel["plannedClosures"]),
        )


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("FEIL:", error, file=sys.stderr)
        sys.exit(1)
