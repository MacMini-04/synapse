# Spreading Activation

Spreading activation is a neural network search mechanism where activation starts at seed nodes and propagates across weighted edges. It mimics how biological neural networks retrieve associative memories.

Parameters:
- **Decay**: how much activation diminishes per hop
- **Threshold**: minimum activation to fire a neuron
- **Leak**: retention of existing activation between steps
- **Seed count**: number of starting nodes selected via embedding similarity

Used in Synapse for information retrieval — query embeddings seed the network, and the firing trace determines which notes to return.

[[concepts/neural-networks]] (biological inspiration)
[[concepts/react]] (the dashboard visualizes firing traces)
