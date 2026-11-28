"""Safety layer for the Siemens x hack@TUM data-center challenge.

Modules:
    spec       plant description (from the public /capabilities API) and the
               explicit modelling assumptions the estimator relies on
    estimator  set-membership state estimator: sensor samples -> per-rack
               belief with conservative intervals, occupancy and fire levels
    client     thin HTTP client for the controller API
    agents     scripted test agents (silent, hermes-table replica, random)
    driver     clock-stepping test driver with a ground-truth oracle
"""
