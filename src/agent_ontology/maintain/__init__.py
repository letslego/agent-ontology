"""The maintenance path: keep the ontology current with one model step.

    snapshot    read the catalog, diff it against the last run          (code)
    extractors  profiles, joins mined from query logs, rename scores    (code)
    jointest    run every proposed join on sampled data                 (code)
    worker      turn a gap and its evidence into a proposal             (model)
    pipeline    tie it together and write a reviewable change           (code)
"""
