"""Time samples in the XML subset read by Microsoft's InstrumentsProcessor.

This is an interchange format for WPA, not a native .trace bundle. The
millisecond weight is the requested timer period, not a cycle count.
"""

import re
from xml.etree.ElementTree import Element, SubElement, tostring

COLUMNS = (
    ("sample-time", "Sample Time"),
    ("thread", "Thread"),
    ("process", "Process"),
    ("core", "Core"),
    ("thread-state", "State"),
    ("weight", "Weight"),
    ("backtrace", "Backtrace"),
)


def clean(value):
    # WPAExporter 11.7 silently drops non-ASCII characters in CSV.
    # Escape them in this interchange format only. The other files stay UTF-8.
    return re.sub(r"[\x00-\x1f]", " ", value).encode("ascii", "backslashreplace").decode("ascii")


def write(data, output):
    pid = str(data["pid"])
    name = clean(data["app"])
    if data.get("samplingMode") == "pmi" or data.get("interval") is None:
        weight_text = str(int((data.get("pmi") or {}).get("threshold") or 1))
    else:
        weight_text = str(int(data["interval"] * 1_000_000))
    schema = Element("schema", name="time-profile")
    for kind, label in COLUMNS:
        col = SubElement(schema, "col")
        SubElement(col, "mnemonic").text = kind
        SubElement(col, "name").text = label
        SubElement(col, "engineering-type").text = kind
    # The plugin caches ids across different element types within each node.
    seen = {}

    def entry(parent, tag, key, **attrs):
        identity = tag, key
        if identity in seen:
            SubElement(parent, tag, ref=seen[identity])
            return None
        seen[identity] = str(len(seen) + 1)
        return SubElement(parent, tag, id=seen[identity], **attrs)

    def process(parent):
        proc = entry(parent, "process", pid, fmt=f"{name} ({pid})")
        if proc is not None:
            SubElement(proc, "pid", fmt=pid).text = pid
            SubElement(proc, "device-session", fmt="iPhone").text = "iPhone"

    with (output / "time-profile.xml").open("wb") as f:
        # The processor concatenates documents under its own root.
        f.write(b"<trace-query-result><node>")
        f.write(tostring(schema))
        for ms, tid, indices in data["samples"]:
            row = Element("row")
            SubElement(row, "sample-time").text = str(round(ms * 1_000_000))
            label = clean(data.get("threadNames", {}).get(str(tid)) or "Thread")
            thread = entry(row, "thread", tid, fmt=f"{label} ({tid:#x}) ({name}, pid: {pid})")
            if thread is not None:
                SubElement(thread, "tid", fmt=hex(tid)).text = str(tid)
                process(thread)
            process(row)
            SubElement(row, "core", fmt="Unknown")
            state = "Running" if data.get("stackFormat") == "arm64-kperf-running-v1" else "Unknown"
            SubElement(row, "thread-state", fmt=state)
            SubElement(row, "weight").text = weight_text
            trace = SubElement(row, "backtrace")
            # WPA expects the leaf first. The interned recording is root first.
            for ix in reversed(indices):
                value = data["frames"][ix]
                frame = entry(trace, "frame", ix, name=clean(value["name"]))
                if frame is not None:
                    module = clean(value["module"])
                    uuid = data.get("uuid", "") if value["client"] else ""
                    SubElement(frame, "binary", name=module, arch="arm64", UUID=uuid)
            f.write(tostring(row, encoding="utf-8"))
        f.write(b"</node></trace-query-result>\n")
