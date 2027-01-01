# Live TrustGraph parity evidence

[Run evidence](live-parity-20270101.json) records the TrustGraph 3.2.5 run
on January 1, 2027 (KST). Extraction used a deterministic plugin with
intentionally ungrounded probe claims, not an LLM.

Pulsar connections had previously dropped. The Pulsar BookKeeper bookie
container had stopped at 03:24 KST and had not been restarted. The whole
TrustGraph stack was stopped and restarted in dependency order: ZooKeeper,
Cassandra, Qdrant, and Garage; then BookKeeper; then Pulsar; then control;
then the other processors; then the API gateway and UI. No container OOM
was recorded. Ollama was idle and was left running.

Before the query fix, Q1 and Q2 returned rows but no quotes or sources.
After the fix, `scripts/load_and_verify.sh` exited 0 with
`Parity OK (all four queries)`. SHACL conformed before loading and on the
exported graph. The export contained 1,440 triples and matched the input.

| Query | Result (matched rdflib) |
| --- | --- |
| Q1 | 31 rows |
| Q2 | 6 rows |
| Q3 | 0 rows |
| Q4 | 31 engrams, 37 evidence segments, 6 rejected claims |
