import os
import re
import json
import html
import urllib.request
import urllib.error
import time
from datetime import datetime, timedelta
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo

SOURCE_URL = "https://www.macvicarconsulting.com/readings/readingsmobil.htm"
NTFY_TOPIC = os.environ["NTFY_TOPIC"]
STATE_FILE = Path("state.json")
HISTORY_FILE = Path("spillway_history.json")
LOCAL_TZ = ZoneInfo("America/New_York")

# Existing flow-change alert behavior.
CHANGE_THRESHOLD = 100

# Predictive warning settings.
PREDICTION_DISTANCE_FT = 0.10
MIN_HISTORY_EVENTS = 5
PREDICTION_VALIDITY_HOURS = 24
S46_MAJOR_FLOW_CFS = 100

SPILLWAYS = {
    "S80":  {"name": "Stuart Locks"},
    "S99":  {"name": "Fort Pierce"},
    "S49":  {"name": "Port St. Lucie"},
    "S97":  {"name": "Palm City"},
    "S46":  {"name": "Jupiter"},
    "S44":  {"name": "N. Palm Beach"},
    "S155": {"name": "Lake Worth"},
    "S41":  {"name": "Boynton Beach"},
    "S40":  {"name": "Delray Beach"},
    "G56":  {"name": "Boca Raton"},
    "S37A": {"name": "Pompano Beach"},
}


# Alternate MacVicar views publish the same structure readings.
SOURCE_URLS = (
    SOURCE_URL,
    "https://www.macvicarconsulting.com/readings2/all.htm",
    "https://www.macvicarconsulting.com/readings/",
)


def fetch_html():
    errors = []
    for url in SOURCE_URLS:
        for attempt in range(2):
            try:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "spillway-alert-monitor/1.0"},
                )
                with urllib.request.urlopen(req, timeout=12) as resp:
                    page = resp.read().decode("utf-8", errors="replace")
                # Reject partial/non-table responses rather than silently
                # dropping spillway readings or generating bogus transitions.
                readings = parse_readings(page)
                if len(readings) != len(SPILLWAYS):
                    missing = sorted(set(SPILLWAYS) - set(readings))
                    raise ValueError(f"incomplete MacVicar page; missing: {missing}")
                if url != SOURCE_URL:
                    print(f"Using alternate MacVicar source: {url}", flush=True)
                return page
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                errors.append(f"{url} attempt {attempt + 1}: {exc}")
                print(f"MacVicar fetch failed: {errors[-1]}", flush=True)
                if attempt == 0:
                    time.sleep(1)
    raise RuntimeError(
        "All MacVicar sources failed; no alert state was changed. "
        + "; ".join(errors)
    )


def strip_tags(value):
    value = re.sub(r"<script.*?</script>", " ", value, flags=re.I | re.S)
    value = re.sub(r"<style.*?</style>", " ", value, flags=re.I | re.S)
    value = re.sub(r"<[^>]+>", " ", value)
    value = html.unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def parse_readings(page):
    readings = {}
    rows = re.findall(r"<tr\b[^>]*>(.*?)</tr>", page, flags=re.I | re.S)

    for row in rows:
        text = strip_tags(row)

        for site in SPILLWAYS:
            if not re.search(rf"\b{re.escape(site)}\b", text, flags=re.I):
                continue

            m = re.search(rf"\b{re.escape(site)}\b(.*)", text, flags=re.I)
            if not m:
                continue

            nums = re.findall(r"-?\d+(?:\.\d+)?", m.group(1))
            if len(nums) >= 3:
                readings[site] = {
                    "flow": float(nums[0]),
                    "upstream": float(nums[1]),
                    "downstream": float(nums[2]),
                }

    return readings


def load_json(path, default):
    if not path.exists():
        return default

    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def save_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def ntfy(title, message, priority="high"):
    # Use custom emojis for transitions and predictive warnings.
    if title.endswith(" OPENED") or title.endswith(" STARTING TO OPEN"):
        prefix = "🥳"
    elif title.endswith(" CLOSED"):
        prefix = "🥀🙂‍↕️"
    elif title.endswith(" MAY OPEN SOON") or title.endswith(" MAY CLOSE SOON"):
        prefix = "🔜 😬"
    else:
        prefix = "🫪🚨"

    # S46 Jupiter increases/openings are max-priority SUPER ALERTS.
    if (title.startswith("S46 Jupiter OPENED") or
            title.startswith("S46 Jupiter INCREASED") or
            title.startswith("S46 Jupiter FLOW REACHED")):
        title = f"SUPER ALERT — {title}"
        prefix = "🚨🚨🚨"
        priority = "max"

    # Post JSON instead of an RFC-2047 encoded Title HTTP header.
    # Long emoji-rich headers can be folded and rejected by nginx (HTTP 400).
    priorities = {"min": 1, "low": 2, "default": 3, "high": 4, "max": 5}
    payload = {
        "topic": NTFY_TOPIC,
        "title": f"{prefix} {title}",
        "message": message,
        "priority": priorities[priority],
    }
    req = urllib.request.Request(
        "https://ntfy.sh/",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )

    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        details = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"ntfy rejected {title!r} with HTTP {exc.code}: {details[:500]}"
        ) from exc


def fmt_flow(x):
    return str(int(x)) if float(x).is_integer() else f"{x:g}"


def event_levels(history, site, event_type):
    levels = []
    for event in history.get("events", []):
        if event.get("site") != site or event.get("event") != event_type:
            continue
        try:
            levels.append(float(event["upstream"]))
        except (KeyError, TypeError, ValueError):
            continue
    return levels


def record_transition(history, site, name, event_type, current):
    event = {
        "site": site,
        "name": name,
        "event": event_type,
        "timestamp": datetime.now(LOCAL_TZ).isoformat(timespec="seconds"),
        "flow": current["flow"],
        "upstream": current["upstream"],
        "downstream": current["downstream"],
    }
    history.setdefault("events", []).append(event)
    return event


def record_prediction(history, site, event_type, current, threshold, count):
    # Keep a permanent record of sent predictions for future accuracy analysis.
    history.setdefault("predictions", []).append({
        "site": site,
        "event": event_type,
        "sent_at": datetime.now(LOCAL_TZ).isoformat(timespec="seconds"),
        "upstream": current["upstream"],
        "threshold": threshold,
        "historical_events": count,
        "status": "pending",
    })


def resolve_predictions(history, site, transition=None):
    now = datetime.now(LOCAL_TZ)
    for prediction in history.get("predictions", []):
        if prediction.get("site") != site or prediction.get("status") != "pending":
            continue
        elapsed = now - datetime.fromisoformat(prediction["sent_at"])
        if transition is not None:
            if (prediction["event"] == transition and
                    timedelta(0) <= elapsed <= timedelta(hours=PREDICTION_VALIDITY_HOURS)):
                prediction["status"] = "correct"
                prediction["lead_minutes"] = round(elapsed.total_seconds() / 60, 1)
            else:
                prediction["status"] = "incorrect" if prediction["event"] != transition else "expired"
            prediction["resolved_at"] = now.isoformat(timespec="seconds")
        elif elapsed > timedelta(hours=PREDICTION_VALIDITY_HOURS):
            prediction["status"] = "expired"
            prediction["resolved_at"] = now.isoformat(timespec="seconds")


def transition_message(site, name, event_type, event, history):
    levels = event_levels(history, site, event_type)
    avg_level = mean(levels)
    label = "opening" if event_type == "opened" else "closing"
    state_change = "CLOSED → OPEN" if event_type == "opened" else "OPEN → CLOSED"

    extra = ""
    if site == "S49" and event_type == "closed":
        extra = "\n\nAmir, commence the SHADATHON."

    return (
        f"{site} {name}\n\n"
        f"State: {state_change}\n"
        f"Current flow: {fmt_flow(event['flow'])} CFS\n"
        f"Upstream at {label}: {event['upstream']:.2f} ft\n"
        f"Downstream: {event['downstream']:.2f} ft\n\n"
        f"Historical {label}s: {len(levels)}\n"
        f"Average {label} level: {avg_level:.2f} ft\n"
        f"Median {label} level: {median(levels):.2f} ft"
        f"{extra}\n\n"
        f"Source: MacVicar Consulting"
    )


def prediction_message(site, name, action, current, threshold, count):
    event_word = "opening" if action == "OPEN" else "closing"
    distance = abs(current["upstream"] - threshold)

    return (
        f"{site} {name}\n\n"
        f"Current upstream: {current['upstream']:.2f} ft\n"
        f"Historical median {event_word} level: {threshold:.2f} ft\n"
        f"Distance: {distance:.2f} ft\n"
        f"Current flow: {fmt_flow(current['flow'])} CFS\n"
        f"Historical {event_word}s: {count}\n\n"
        f"Source: MacVicar Consulting"
    )


def main():
    page = fetch_html()
    readings = parse_readings(page)

    missing = [s for s in SPILLWAYS if s not in readings]
    if missing:
        print("WARNING: Could not parse:", ", ".join(missing))

    old_state = load_json(STATE_FILE, {})
    new_state = {site: dict(value) for site, value in old_state.items()}
    history = load_json(HISTORY_FILE, {"events": []})

    if not isinstance(history, dict) or not isinstance(history.get("events"), list):
        history = {"events": []}

    for site, cfg in SPILLWAYS.items():
        if site not in readings:
            continue

        r = readings[site]
        current_flow = r["flow"]
        current_open = current_flow > 0

        site_state = dict(old_state.get(site, {}))
        baseline = site_state.get("baseline")

        # If the earlier implementation already seeded last_flow, use it once
        # to migrate cleanly to the lighter open/closed state model.
        previous_open = site_state.get("is_open")
        if previous_open is None and site_state.get("last_flow") is not None:
            previous_open = float(site_state["last_flow"]) > 0

        # Remove old per-reading fields so state.json does not change every run.
        site_state.pop("last_flow", None)
        site_state.pop("last_upstream", None)
        site_state.pop("last_downstream", None)

        if baseline is None:
            baseline = current_flow
            site_state["baseline"] = current_flow

        baseline = float(baseline)
        change = current_flow - baseline

        # Do not issue a late milestone alert for an already-open S46.
        if site == "S46" and "s46_major_flow_sent" not in site_state:
            site_state["s46_major_flow_sent"] = bool(previous_open) and baseline >= S46_MAJOR_FLOW_CFS

        print(
            f"{site} {cfg['name']}: "
            f"flow={current_flow} baseline={baseline} change={change:+g}"
        )

        # First observation after the upgrade: establish status without
        # manufacturing a false opening or closing event.
        if previous_open is None:
            site_state["is_open"] = current_open
            site_state.setdefault("open_warning_sent", False)
            site_state.setdefault("close_warning_sent", False)
            new_state[site] = site_state
            continue

        previous_open = bool(previous_open)
        transition = None

        if not previous_open and current_open:
            transition = "opened"
        elif previous_open and not current_open:
            transition = "closed"

        resolve_predictions(history, site, transition)

        if transition:
            event = record_transition(
                history,
                site,
                cfg["name"],
                transition,
                r,
            )

            if transition == "opened":
                if site == "S46":
                    major_flow = current_flow >= S46_MAJOR_FLOW_CFS
                    title = (f"{site} {cfg['name']} OPENED" if major_flow
                             else f"{site} {cfg['name']} STARTING TO OPEN")
                    site_state["s46_major_flow_sent"] = major_flow
                else:
                    title = f"{site} {cfg['name']} OPENED"
                ntfy(
                    title,
                    transition_message(site, cfg["name"], "opened", event, history),
                    priority="default" if site == "S37A" else "high",
                )
            else:
                ntfy(
                    f"{site} {cfg['name']} CLOSED",
                    transition_message(site, cfg["name"], "closed", event, history),
                    priority="default" if site == "S37A" else "high",
                )
                if site == "S46":
                    site_state["s46_major_flow_sent"] = False

            # The transition is already the meaningful alert; reset the CFS
            # baseline so it does not also produce a duplicate flow-change alert.
            site_state["baseline"] = current_flow
            site_state["open_warning_sent"] = False
            site_state["close_warning_sent"] = False

        else:
            if (site == "S46" and current_open and
                    not site_state.get("s46_major_flow_sent", False) and
                    current_flow >= S46_MAJOR_FLOW_CFS):
                ntfy(
                    f"S46 Jupiter FLOW REACHED {fmt_flow(current_flow)} CFS",
                    f"S46 Jupiter flow is now {fmt_flow(current_flow)} CFS.\n\n"
                    f"Upstream: {r['upstream']:.2f} ft\n"
                    f"Downstream: {r['downstream']:.2f} ft\n\n"
                    "Source: MacVicar Consulting",
                )
                site_state["s46_major_flow_sent"] = True
                site_state["baseline"] = current_flow
                change = 0

            # S37A only sends notifications for actual opening/closing events.
            # We still keep tracking its state and history normally.
            if site != "S37A":
                # Send cumulative 100+ CFS change alerts.
                if abs(change) >= CHANGE_THRESHOLD:
                    direction = "INCREASED" if change > 0 else "DECREASED"
                    sign = "+" if change > 0 else ""

                    ntfy(
                        f"{site} {cfg['name']} {direction} {abs(change):g} CFS",
                        f"{site} {cfg['name']}\n\n"
                        f"Previous baseline: {fmt_flow(baseline)} CFS\n"
                        f"Current flow: {fmt_flow(current_flow)} CFS\n"
                        f"Change: {sign}{change:g} CFS\n\n"
                        f"Upstream: {r['upstream']:g} ft\n"
                        f"Downstream: {r['downstream']:g} ft\n\n"
                        f"Source: MacVicar Consulting"
                    )
                    site_state["baseline"] = current_flow

                # Closed spillway: warn within 0.10 ft below the historical opening
                # level after at least 5 recorded openings.
                open_levels = event_levels(history, site, "opened")
                if not current_open and len(open_levels) >= MIN_HISTORY_EVENTS:
                    open_threshold = median(open_levels)
                    in_open_zone = (
                        open_threshold - PREDICTION_DISTANCE_FT
                        <= r["upstream"]
                        <= open_threshold
                    )

                    if in_open_zone:
                        if not site_state.get("open_warning_sent", False):
                            ntfy(
                                f"{site} {cfg['name']} MAY OPEN SOON",
                                prediction_message(
                                    site,
                                    cfg["name"],
                                    "OPEN",
                                    r,
                                    open_threshold,
                                    len(open_levels),
                                ),
                            )
                            record_prediction(
                                history, site, "opened", r,
                                open_threshold, len(open_levels),
                            )
                            site_state["open_warning_sent"] = True
                    else:
                        site_state["open_warning_sent"] = False
                else:
                    site_state["open_warning_sent"] = False

                # Open spillway: warn within 0.10 ft above the historical closing
                # level after at least 5 recorded closings.
                close_levels = event_levels(history, site, "closed")
                if current_open and len(close_levels) >= MIN_HISTORY_EVENTS:
                    close_threshold = median(close_levels)
                    in_close_zone = (
                        close_threshold
                        <= r["upstream"]
                        <= close_threshold + PREDICTION_DISTANCE_FT
                    )

                    if in_close_zone:
                        if not site_state.get("close_warning_sent", False):
                            ntfy(
                                f"{site} {cfg['name']} MAY CLOSE SOON",
                                prediction_message(
                                    site,
                                    cfg["name"],
                                    "CLOSE",
                                    r,
                                    close_threshold,
                                    len(close_levels),
                                ),
                            )
                            record_prediction(
                                history, site, "closed", r,
                                close_threshold, len(close_levels),
                            )
                            site_state["close_warning_sent"] = True
                    else:
                        site_state["close_warning_sent"] = False
                else:
                    site_state["close_warning_sent"] = False
            else:
                site_state["open_warning_sent"] = False
                site_state["close_warning_sent"] = False

        site_state["is_open"] = current_open
        new_state[site] = site_state

    save_json(STATE_FILE, new_state)
    save_json(HISTORY_FILE, history)


if __name__ == "__main__":
    main()
