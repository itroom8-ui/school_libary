def chunk_html_lines(lines: list[str], max_len: int = 3800) -> list[str]:
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in lines:
        line_len = len(line)
        if current and current_len + line_len + 1 > max_len:
            chunks.append("\n".join(current))
            current = [line]
            current_len = line_len
        else:
            current.append(line)
            current_len += line_len + 1
    if current:
        chunks.append("\n".join(current))
    return chunks or [""]
