use std::io::{self, Read, Write};
use std::process;

fn decide(mask: i64) -> Result<(i64, i64), &'static str> {
    if !(0..=255).contains(&mask) {
        return Err("expected an integer evidence mask from 0 to 255");
    }
    let mut freeze = 0;
    let mut verified = 0;
    if (mask & 15) == 15 {
        freeze = 1;
        if (mask & 240) == 240 {
            verified = 1;
        }
    }
    Ok((freeze, verified))
}

fn skip_ws(bytes: &[u8], idx: &mut usize) {
    while *idx < bytes.len() && matches!(bytes[*idx], b' ' | b'\t' | b'\r' | b'\n') {
        *idx += 1;
    }
}

fn parse_masks(input: &str) -> Result<Vec<i64>, &'static str> {
    let bytes = input.as_bytes();
    let mut idx = 0;
    skip_ws(bytes, &mut idx);
    if bytes.get(idx) != Some(&b'[') {
        return Err("expected an array");
    }
    idx += 1;
    skip_ws(bytes, &mut idx);
    let mut masks = Vec::new();
    if bytes.get(idx) == Some(&b']') {
        idx += 1;
        skip_ws(bytes, &mut idx);
        return if idx == bytes.len() {
            Ok(masks)
        } else {
            Err("unexpected trailing input")
        };
    }
    loop {
        skip_ws(bytes, &mut idx);
        let start = idx;
        if matches!(bytes.get(idx), Some(b'-')) {
            return Err("expected an integer evidence mask from 0 to 255");
        }
        let mut value: i64 = 0;
        while let Some(&b) = bytes.get(idx) {
            if !b.is_ascii_digit() {
                break;
            }
            if idx > start && bytes[start] == b'0' {
                return Err("leading zero in integer");
            }
            value = value
                .checked_mul(10)
                .and_then(|v| v.checked_add((b - b'0') as i64))
                .ok_or("expected an integer evidence mask from 0 to 255")?;
            if value > 255 {
                return Err("expected an integer evidence mask from 0 to 255");
            }
            idx += 1;
        }
        if idx == start {
            return Err("expected an integer evidence mask");
        }
        masks.push(value);
        skip_ws(bytes, &mut idx);
        match bytes.get(idx) {
            Some(b',') => idx += 1,
            Some(b']') => {
                idx += 1;
                break;
            }
            _ => return Err("expected ',' or ']'"),
        }
    }
    skip_ws(bytes, &mut idx);
    if idx != bytes.len() {
        return Err("unexpected trailing input");
    }
    Ok(masks)
}

fn replay(input: &str) -> Result<String, &'static str> {
    let masks = parse_masks(input)?;
    let mut out = String::from("[");
    for (i, mask) in masks.into_iter().enumerate() {
        let (freeze, verified) = decide(mask)?;
        if i > 0 {
            out.push(',');
        }
        out.push_str(&format!("[{mask},{freeze},{verified}]"));
    }
    out.push(']');
    Ok(out)
}

fn main() {
    let mut input = String::new();
    if let Err(err) = io::stdin().read_to_string(&mut input) {
        eprintln!("{err}");
        process::exit(1);
    }
    match replay(&input) {
        Ok(out) => {
            if let Err(err) = writeln!(io::stdout(), "{out}") {
                eprintln!("{err}");
                process::exit(1);
            }
        }
        Err(err) => {
            eprintln!("{err}");
            process::exit(1);
        }
    }
}
