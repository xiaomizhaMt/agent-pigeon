"""Strict DER X.500 O/CN extraction; display DN separators are not trusted syntax."""


def subject_names(raw: bytes) -> dict[str, str]:
    if not 0 < len(raw) <= 16_384:
        raise ValueError("certificate_subject_limit")

    def read(data: bytes, at: int) -> tuple[int, bytes, int]:
        if at + 2 > len(data):
            raise ValueError("certificate_subject_invalid")
        tag, size = data[at], data[at + 1]
        at += 2
        if size & 0x80:
            width = size & 0x7F
            if not 1 <= width <= 3 or at + width > len(data) or data[at] == 0:
                raise ValueError("certificate_subject_invalid")
            size = int.from_bytes(data[at : at + width], "big")
            at += width
            if size < 128:
                raise ValueError("certificate_subject_invalid")
        end = at + size
        if end > len(data):
            raise ValueError("certificate_subject_invalid")
        return tag, data[at:end], end

    tag, name, end = read(raw, 0)
    if tag != 0x30 or end != len(raw):
        raise ValueError("certificate_subject_invalid")
    found: dict[str, list[str]] = {"organization": [], "common_name": []}
    at = 0
    while at < len(name):
        tag, rdn, at = read(name, at)
        if tag != 0x31 or not rdn:
            raise ValueError("certificate_subject_invalid")
        position = 0
        while position < len(rdn):
            tag, attribute, position = read(rdn, position)
            if tag != 0x30:
                raise ValueError("certificate_subject_invalid")
            oid_tag, oid, next_at = read(attribute, 0)
            value_tag, value, last = read(attribute, next_at)
            if oid_tag != 0x06 or last != len(attribute):
                raise ValueError("certificate_subject_invalid")
            key = {b"\x55\x04\x0a": "organization", b"\x55\x04\x03": "common_name"}.get(oid)
            if key is None:
                continue
            encoding = {
                0x0C: "utf-8",
                0x13: "ascii",
                0x16: "ascii",
                0x1E: "utf-16-be",
                0x1C: "utf-32-be",
                0x14: "latin1",
            }.get(value_tag)
            if encoding is None:
                raise ValueError("certificate_subject_invalid")
            text = value.decode(encoding, "strict").strip()
            if not text or len(text) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in text):
                raise ValueError("certificate_subject_invalid")
            found[key].append(text)
    if any(len(values) != 1 for values in found.values()):
        raise ValueError("certificate_subject_ambiguous")
    return {key: values[0] for key, values in found.items()}
