# Rationale: Duplicate JSON key detection for key responses

A previous draft of this note argued that a SHOULD was too weak. The current
MSC already mandates raw-byte duplicate-key rejection throughout the complete
response document, so that argument is obsolete. See the current requirement
in [MSC4499](../proposals/4499-key-caching.md#L344-L354).

So the normative requirement is already MUST reject. The only question is
whether _detecting_ it should be SHOULD or MUST. I'd argue: keep the MUST
reject, and upgrade the detection guidance too. Here's the case:

1. **This is a known attack class.** Parser divergence attacks exploit exactly
   this — two implementations see different values for the same key. That's the
   _precise threat model_ MSC4499 exists to address.
2. **The payload is a cryptographic identity document.** This isn't a chat
   message where leniency is tolerable. It's server signing keys. The bar should
   be high.
3. **Detection is cheap.** Every major language has a path:
   - Python: `json.loads(data, object_pairs_hook=check_dupes)` — trivial
     one-liner
   - Go: `json.Decoder` token-by-token scan, parser hooks, custom visitors, or
     equivalent parser configuration that observes every object member before
     deserialization
   - Rust: `serde_json` with a custom `Visitor`, tokenizer hooks, or equivalent
     parser configuration that observes every object member before
     deserialization
4. **A SHOULD here means "you can skip it."** And if implementors skip it, you
   get exactly the parser-divergence attack the MSC is trying to prevent — just
   at a different layer.

**Recommendation:** No amendment is needed. The current proposal already
requires duplicate-key rejection on the raw bytes before canonicalization, at
any depth throughout the response document. That requirement is stronger than
the earlier scoped wording this note proposed. See
[proposals/4499-key-caching.md](../proposals/4499-key-caching.md#L344-L354).
