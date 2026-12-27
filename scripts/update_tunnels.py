
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
import xml.etree.ElementTree as ET

import requests

DATEX_URL = (
    "https://datex-server-get-v3-1.atlas.vegvesen.no/"
    "datexapi/GetSituation/pullsnapshotdata?srsName=EPSG:4326"
)

TUNNELS = [
    "Operatunnelen",
    "Oslofjordtunnelen",
    "Nordbytunnelen",
    "Nøstvettunnelen",
]


def local_name(tag):
    return str(tag).rsplit("}", 1)[-1].split(":")[-1].lower()


def read_text(element):
    return " ".join(
        part.strip()
        for part in element.itertext()
        if part and part.strip()
    )


def first_field(element, field_names):
    for child in element.iter():
        if local_name(child.tag) in field_names:
            value = read_text(child)
            if value:
                return value
    return ""


def attribute(element, name):
    for key, value in element.attrib.items():
        if local_name(key) == name.lower():
            return value
    return ""


def make_message(situation, record):
    kind = attribute(record, "type")
    if ":" in kind:
        kind = kind.rsplit(":", 1)[-1]

    description = first_field(
        record,
        {
            "generalpubliccomment",
            "publiccomment",
            "comment",
            "situationdescription",
            "description",
        },
    )

    if not description:
        description = (
            "Tunnelnavnet finnes i en DATEX-hendelse. "
            "Hendelsen må kontrolleres nærmere."
        )

    return {
        "type": kind or "Ukjent hendelsestype",
        "summary": description[:600],
        "validityStatus": first_field(
            record, {"validitystatus"}
        ),
        "startTime": first_field(
            record, {"overallstarttime"}
        ),
        "endTime": first_field(
            record, {"overallendtime"}
        ),
        "versionTime": first_field(
            record, {"situationrecordversiontime"}
        ),
        "situationId": attribute(situation, "id"),
        "recordId": attribute(record, "id"),
    }


def main():
    username = os.environ.get("DATEX_USERNAME", "").strip()
    password = os.environ.get("DATEX_PASSWORD", "")

    if not username or not password:
        raise RuntimeError(
            "DATEX_USERNAME eller DATEX_PASSWORD mangler i GitHub Secrets."
        )

    print("Henter DATEX II 3.1 ...")

    response = requests.get(
        DATEX_URL,
        auth=(username, password),
        timeout=(20, 120),
    )

    print(f"HTTP-status fra DATEX: {response.status_code}")
    response.raise_for_status()

    print("Leser XML ...")

    root = ET.fromstring(response.content)

    situations = [
        element
        for element in root.iter()
        if local_name(element.tag) == "situation"
    ]

    print(f"Fant {len(situations)} situasjoner.")

    results = []

    for tunnel in TUNNELS:
        search_text = " ".join(tunnel.casefold().split())
        matches = []

        for situation in situations:
            situation_text = " ".join(
                read_text(situation).casefold().split()
            )

            if search_text not in situation_text:
                continue

            records = [
                item
                for item in situation.iter()
                if local_name(item.tag) == "situationrecord"
            ]

            for record in records:
                matches.append(make_message(situation, record))

            if not records:
                matches.append({
                    "type": "Ukjent",
                    "summary": (
                        "Tunnelnavnet ble funnet, "
                        "men ingen hendelsespost ble funnet."
                    ),
                    "validityStatus": "",
                    "startTime": "",
                    "endTime": "",
                    "versionTime": "",
                    "situationId": attribute(situation, "id"),
                    "recordId": "",
                })

        results.append({
            "id": tunnel,
            "name": tunnel,
            "state": (
                "reported" if matches else "no_reported_event"
            ),
            "label": (
                "Melding funnet"
                if matches
                else "Ingen melding funnet med tunnelnavnet"
            ),
            "note": (
                "Navnet er funnet i DATEX-teksten. Dette er ikke i seg selv "
                "en bekreftet driftsstatus eller geografisk kontroll."
                if matches
                else
                "Ingen melding med tunnelnavnet ble funnet i teksten. "
                "Dette bekrefter ikke at tunnelen er åpen."
            ),
            "messages": matches[:5],
        })

    output = {
        "source": "Statens vegvesen – DATEX II 3.1",
        "dataStatus": "ok",
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
        "matchingMethod": (
            "Foreløpig søk etter tunnelnavn i DATEX-teksten"
        ),
        "situationCount": len(situations),
        "tunnels": results,
    }

    Path("tunnel-status.json").write_text(
        json.dumps(output, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print("Filen tunnel-status.json er opprettet.")

    for item in results:
        print(f"- {item['name']}: {item['label']}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"FEIL: {exc}", file=sys.stderr)
        sys.exit(1)
