# Limitations

- The repository contains one descriptive K-on/K-off pair. Both sides reached
  native reward 1 with four legal actions and five observations; the pair is not
  a causal experiment. `causal_isolation=unverified` and `causal_effect=unknown`.
- There are zero verified golden cases. Do not read the included pair as a
  knowledge gain, a non-inferiority result, or evidence for DELEGATE.
- The historical pair ran on a shared WorkArena instance. The instance state was
  not reset for a controlled replay, so the pair supports description only.
- Model identifiers in the configs are runtime aliases. The provider may change
  the underlying weights; results are not guaranteed to reproduce bit-for-bit.
- The bundled sample data is synthetic and exists to demonstrate the interface.
  It is not a run, a benchmark result, or evidence for any claim.
- Raw traces, SQLite indexes, screenshots, and instance records are withheld.
  The public artifact can verify the derived result, not reconstruct the run.
- The console is a local research tool, not a multi-user service. It has no
  authentication; do not expose it to an untrusted network.
