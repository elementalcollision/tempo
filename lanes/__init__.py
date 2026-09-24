"""lanes: lane-parallel co-simulation of TEMPO (one random program per lane).

See lanes/README.md. Modules:

    paths      sys.path setup for tools.tempo and test/cosim
    events     the per-lane pad-edge hash shared by every simulator
    netlist    Yosys JSON (generic gates or liberty cells) -> flat levelised program
    sim_cpu    bit-sliced numpy evaluator of a compiled netlist (64 lanes per word)
    iss_vec    vectorised port of tools/tempo/iss.py (arrays of shape [L])
    run        the harness: seeds -> both simulators -> per-lane comparison
    sim_mlx    the same netlist evaluator as a Metal kernel through MLX
"""
