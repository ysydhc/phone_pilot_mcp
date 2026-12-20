use serde_json::Value;
use std::io::{self, BufRead, BufWriter, Stdout, Write};
use std::sync::{Arc, Mutex};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum WireFraming {
    Newline,
    ContentLength,
}

#[derive(Clone)]
pub struct ClientStdout {
    inner: Arc<Mutex<(BufWriter<Stdout>, WireFraming)>>,
}

impl ClientStdout {
    pub fn new() -> Self {
        let writer = BufWriter::with_capacity(64 * 1024, io::stdout());
        Self {
            inner: Arc::new(Mutex::new((writer, WireFraming::Newline))),
        }
    }

    pub fn set_framing(&self, framing: WireFraming) {
        if let Ok(mut guard) = self.inner.lock() {
            guard.1 = framing;
        }
    }

    pub fn write_value(&self, msg: &Value) -> io::Result<()> {
        let bytes = serde_json::to_vec(msg)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        self.write_raw(&bytes)
    }

    pub fn write_raw(&self, compact_json: &[u8]) -> io::Result<()> {
        let mut guard = self
            .inner
            .lock()
            .map_err(|_| io::Error::new(io::ErrorKind::Other, "stdout mutex poisoned"))?;
        let framing = guard.1;
        write_framed_bytes(&mut guard.0, compact_json, framing)
    }
}

pub fn read_jsonrpc_message<R: BufRead>(reader: &mut R) -> Option<(Vec<u8>, WireFraming)> {
    loop {
        let mut line = String::new();
        let n = reader.read_line(&mut line).ok()?;
        if n == 0 {
            return None;
        }
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        if trimmed.len() >= 15 && trimmed[..15].eq_ignore_ascii_case("content-length:") {
            let mut content_len = trimmed[15..].trim().parse::<usize>().ok()?;
            loop {
                let mut hdr = String::new();
                let hn = reader.read_line(&mut hdr).ok()?;
                if hn == 0 || hdr == "\r\n" || hdr == "\n" {
                    break;
                }
                if hdr.len() >= 15 && hdr[..15].eq_ignore_ascii_case("content-length:") {
                    if let Ok(cl) = hdr[15..].trim().parse::<usize>() {
                        content_len = cl;
                    }
                }
            }
            let mut buf = vec![0u8; content_len];
            reader.read_exact(&mut buf).ok()?;
            return Some((buf, WireFraming::ContentLength));
        }
        return Some((trimmed.as_bytes().to_vec(), WireFraming::Newline));
    }
}

pub fn write_framed_bytes<W: Write>(
    writer: &mut W,
    bytes: &[u8],
    framing: WireFraming,
) -> io::Result<()> {
    match framing {
        WireFraming::Newline => {
            writer.write_all(bytes)?;
            writer.write_all(b"\n")?;
        }
        WireFraming::ContentLength => {
            write!(writer, "Content-Length: {}\r\n\r\n", bytes.len())?;
            writer.write_all(bytes)?;
        }
    }
    writer.flush()
}

pub fn normalize_single_line_json(raw: &[u8]) -> Option<Vec<u8>> {
    if !raw.contains(&b'\n') && !raw.contains(&b'\r') {
        return Some(raw.to_vec());
    }
    let val: Value = serde_json::from_slice(raw).ok()?;
    serde_json::to_vec(&val).ok()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::io::Cursor;

    #[test]
    fn test_newline_framing_skips_blank_lines() {
        let input = b"\n   \n{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"ping\"}\n\n";
        let mut cursor = Cursor::new(&input[..]);
        let (msg, framing) = read_jsonrpc_message(&mut cursor).expect("one message");
        assert_eq!(framing, WireFraming::Newline);
        let parsed: Value = serde_json::from_slice(&msg).unwrap();
        assert_eq!(parsed["method"], "ping");
        assert!(read_jsonrpc_message(&mut cursor).is_none());
    }

    #[test]
    fn test_content_length_framing_roundtrip() {
        let payload = serde_json::to_vec(&json!({"jsonrpc": "2.0", "id": 2, "result": {}})).unwrap();
        let mut wire_buf = Vec::new();
        write_framed_bytes(&mut wire_buf, &payload, WireFraming::ContentLength).unwrap();

        let mut cursor = Cursor::new(wire_buf);
        let (decoded, framing) = read_jsonrpc_message(&mut cursor).expect("framed msg");
        assert_eq!(framing, WireFraming::ContentLength);
        assert_eq!(decoded, payload);
    }
}
