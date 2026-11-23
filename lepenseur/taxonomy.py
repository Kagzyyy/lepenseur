"""The areas of AI and mathematics a concept can belong to.

An area is a cluster in the knowledge graph: it has a label and a colour, and concepts of the same
area are drawn together. The list is closed on purpose. The scoper must pick one, which keeps
cluster labels stable across users and makes the domain boundary explicit.
"""
from __future__ import annotations

# key -> (label, colour, the kind of topic that belongs here). Order is the order clusters are laid out.
AREAS: dict[str, tuple[str, str, str]] = {
    # mathematics
    "linear_algebra": ("Linear Algebra", "#70a9b5", "vectors, matrices, eigen-decompositions, SVD, tensors"),
    "calculus": ("Calculus & Analysis", "#7d9db5", "derivatives, integrals, series, limits, convexity, real and complex analysis"),
    "probability": ("Probability", "#d5a64a", "random variables, distributions, expectation, Markov chains, stochastic processes, concentration"),
    "statistics": ("Statistics", "#c68a3e", "estimation, hypothesis testing, regression, Bayesian inference, bias and variance"),
    "optimization": ("Optimization", "#cf7a4a", "gradient descent, convex optimization, constrained optimization, duality, saddle points"),
    "information_theory": ("Information Theory", "#c0707f", "entropy, KL divergence, mutual information, coding, compression"),
    "discrete_math": ("Discrete Math & Logic", "#9f86b0", "logic, sets, graphs, combinatorics, computability, complexity"),
    "algebra_geometry": ("Algebra & Geometry", "#8a82a8", "groups, rings, topology, differential geometry, number theory"),
    "numerical": ("Numerical Methods", "#8e9494", "floating point, numerical linear algebra, differentiation, integration, approximation"),
    # artificial intelligence
    "learning_theory": ("Learning Theory", "#4f9a8f", "generalisation, PAC learning, VC dimension, bias-complexity, kernels"),
    "deep_learning": ("Deep Learning", "#6a8fc0", "neural networks, backpropagation, architectures, normalisation, training dynamics"),
    "generative_models": ("Generative Models", "#9db55a", "VAEs, GANs, diffusion, flows, autoregressive models, energy-based models"),
    "language_models": ("Language Models", "#6ba56f", "tokenisation, attention, transformers, pretraining, scaling, decoding, RLHF"),
    "agents": ("Language Model Agents", "#8d8fc4", "tool use, planning, memory, multi-agent systems, retrieval, evaluation of agents"),
    "reinforcement_learning": ("Reinforcement Learning", "#579db4", "MDPs, value functions, policy gradients, exploration, bandits"),
    "multimodal": ("Multimodality & Vision", "#cc6f6a", "vision, convolutions, vision transformers, contrastive and cross-modal learning, speech"),
    "embodied": ("Embodied AI & Robotics", "#b9604f", "control, perception, planning, simulation, robot learning"),
    "trustworthy": ("Trustworthy AI", "#b86f9c", "safety, alignment, fairness, privacy, robustness, interpretability"),
    "science_ai": ("Scientific & Biomedical AI", "#d49a8e", "AI for science, protein and molecular models, medical imaging, physics-informed learning"),
    "classical_ai": ("Classical AI & Search", "#b5ae9f", "search, planning, knowledge representation, probabilistic graphical models, constraint solving"),
}

DEFAULT_AREA = "deep_learning"


def label(key: str) -> str:
    return AREAS.get(key, AREAS[DEFAULT_AREA])[0]


def valid(key: str) -> str:
    """The key if it is a known area, else the default. Model output is never trusted to be on the list."""
    return key if key in AREAS else DEFAULT_AREA


def describe() -> str:
    """The area list as it is shown to a model."""
    return "\n".join(f"- {k}: {v[0]} ({v[2]})" for k, v in AREAS.items())


def public() -> list[dict]:
    return [{"key": k, "label": v[0], "color": v[1]} for k, v in AREAS.items()]
