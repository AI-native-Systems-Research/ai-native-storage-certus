//! Replays an `IEvictionPolicy` op sequence through one of Certus's eviction-policy crates.
//!
//! stdin: `{"policy": "lru"|"optimized"|"session-lists", "ops": [...]}`, each op an object
//! tagged by `"op"`:
//!
//! - `{"op":"create_pool"}`                         -> `{"pool":P}`
//! - `{"op":"track","pool":P,"key":K,"session":S}`  -> `{"handle":[P,I]}` or `{"err":E}`
//! - `{"op":"touch","h":H}`                         -> `{"ok":true}` or `{"err":E}`
//! - `{"op":"batch_touch","hs":[H,...]}`            -> `{"ok":true}` or `{"err":E}`
//! - `{"op":"remove","h":H}`                        -> `{"ok":true}` or `{"err":E}`
//! - `{"op":"next_to_evict","pool":P}`              -> `{"victim":K}` or `{"victim":null}`
//! - `{"op":"candidates","pool":P,"n":N}`           -> `{"keys":[K,...]}`
//! - `{"op":"len","pool":P}`                        -> `{"len":N}`
//! - `{"op":"clear_pool","pool":P}`                 -> `{"ok":true}`
//!
//! A handle `H` is `[pool, index]`, raw. `E` is `"InvalidPool(P)"` or `"InvalidHandle"`.
//! stdout: one result line per op, in order, formatted by hand so the Go side can print the
//! same bytes.

use std::io::{self, BufWriter, Read, Write};
use std::sync::Arc;

use component_core::query_interface;
use interfaces::{BlockSemantics, EvictionHandle, EvictionPolicyError, IEvictionPolicy};
use serde::Deserialize;

#[derive(Deserialize)]
struct Input {
    policy: String,
    ops: Vec<Op>,
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
enum Op {
    CreatePool,
    Track { pool: u32, key: u64, session: u64 },
    Touch { h: (u32, u32) },
    BatchTouch { hs: Vec<(u32, u32)> },
    Remove { h: (u32, u32) },
    NextToEvict { pool: u32 },
    Candidates { pool: u32, n: usize },
    Len { pool: u32 },
    ClearPool { pool: u32 },
}

fn policy(name: &str) -> Arc<dyn IEvictionPolicy + Send + Sync> {
    match name {
        "lru" => {
            let c = eviction_policy_lru::EvictionPolicyLruComponent::new_default();
            query_interface!(c, IEvictionPolicy).expect("lru provides IEvictionPolicy")
        }
        "optimized" => {
            let c = eviction_policy_optimized::EvictionPolicyOptimizedComponent::new_default();
            query_interface!(c, IEvictionPolicy).expect("optimized provides IEvictionPolicy")
        }
        "session-lists" => {
            let c =
                eviction_policy_session_lists::EvictionPolicySessionListsComponent::new_default();
            query_interface!(c, IEvictionPolicy).expect("session-lists provides IEvictionPolicy")
        }
        other => panic!("unknown policy {other:?}"),
    }
}

fn err(e: &EvictionPolicyError) -> String {
    match e {
        EvictionPolicyError::InvalidPool(p) => format!("{{\"err\":\"InvalidPool({p})\"}}"),
        EvictionPolicyError::InvalidHandle => "{\"err\":\"InvalidHandle\"}".to_string(),
    }
}

fn unit(r: Result<(), EvictionPolicyError>) -> String {
    match r {
        Ok(()) => "{\"ok\":true}".to_string(),
        Err(e) => err(&e),
    }
}

fn handle(h: (u32, u32)) -> EvictionHandle {
    EvictionHandle::new(h.0, h.1)
}

fn main() {
    let mut buf = String::new();
    io::stdin().read_to_string(&mut buf).expect("read stdin");
    let input: Input = serde_json::from_str(&buf).expect("parse op sequence");
    let ep = policy(&input.policy);
    let mut out = BufWriter::new(io::stdout().lock());
    for op in input.ops {
        let line = match op {
            Op::CreatePool => format!("{{\"pool\":{}}}", ep.create_pool()),
            Op::Track { pool, key, session } => {
                match ep.track(
                    pool,
                    key,
                    BlockSemantics {
                        session_id: session,
                    },
                ) {
                    Ok(h) => format!("{{\"handle\":[{},{}]}}", h.pool_id(), h.index()),
                    Err(e) => err(&e),
                }
            }
            Op::Touch { h } => unit(ep.touch(handle(h))),
            Op::BatchTouch { hs } => {
                let hs: Vec<EvictionHandle> = hs.into_iter().map(handle).collect();
                unit(ep.batch_touch(&hs))
            }
            Op::Remove { h } => unit(ep.remove(handle(h))),
            Op::NextToEvict { pool } => match ep.identify_next_to_evict(pool) {
                Some(k) => format!("{{\"victim\":{k}}}"),
                None => "{\"victim\":null}".to_string(),
            },
            Op::Candidates { pool, n } => {
                let keys: Vec<String> = ep
                    .get_eviction_candidates(pool, n)
                    .iter()
                    .map(u64::to_string)
                    .collect();
                format!("{{\"keys\":[{}]}}", keys.join(","))
            }
            Op::Len { pool } => format!("{{\"len\":{}}}", ep.len(pool)),
            Op::ClearPool { pool } => {
                ep.clear_pool(pool);
                "{\"ok\":true}".to_string()
            }
        };
        writeln!(out, "{line}").expect("write stdout");
    }
}
