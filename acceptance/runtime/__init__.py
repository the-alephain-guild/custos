"""Self-acceptance of a runtime candidate through its public interfaces only.

Nothing in this package imports the Runner. It starts the candidate image, plays
the control plane and the broker around it, and judges what comes back over HTTP,
NATS, the container's exit and the container's own volume.
"""
