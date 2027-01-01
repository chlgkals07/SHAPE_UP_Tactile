"""Residual network of the learned map: q = base(h) + dmax * tanh(g(phi)).

Layers are Lipschitz-bounded (Liu et al. 2022, arXiv 2202.08345): each row of W is rescaled so
its absolute row sum is at most softplus(c); the network's Lipschitz bound (inf-norm) is the
product of softplus(c) over layers (SiLU is 1.1-Lipschitz, ignored). The last layer starts at
zero, so the map starts exactly at its base.

Export: ``export_npz`` bakes the row scaling into plain weights; ``NumpyResidual`` runs them
without torch (the User PC path).
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from leap_teleop.learned.features import FEATURE_DIM

# max |residual| per LEAP joint (deg). Fingers: [MCP flex, side, PIP, DIP]; thumb 12-15.
DMAX_DEG = np.array([10, 8, 25, 25] * 3 + [30, 30, 30, 30], dtype=np.float32)
HIDDEN = (128, 128, 128)


def build(hidden=HIDDEN, dmax=DMAX_DEG, n_in=FEATURE_DIM):
    import torch
    from torch import nn

    class LipschitzLinear(nn.Module):
        def __init__(self, n_in: int, n_out: int, zero: bool = False) -> None:
            super().__init__()
            self.weight = nn.Parameter(torch.empty(n_out, n_in))
            self.bias = nn.Parameter(torch.zeros(n_out))
            if zero:
                nn.init.zeros_(self.weight)
            else:
                nn.init.kaiming_uniform_(self.weight, a=5 ** 0.5)
            bound = float(self.weight.detach().abs().sum(1).max()) or 1.0
            self.c = nn.Parameter(torch.tensor(np.log(np.expm1(bound)), dtype=torch.float32))

        def scaled_weight(self):
            limit = nn.functional.softplus(self.c)
            rows = self.weight.abs().sum(1, keepdim=True).clamp(min=1e-9)
            return self.weight * torch.clamp(limit / rows, max=1.0)

        def forward(self, x):
            return nn.functional.linear(x, self.scaled_weight(), self.bias)

    class Residual(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            dims = (n_in,) + tuple(hidden)
            self.layers = nn.ModuleList(LipschitzLinear(a, b) for a, b in zip(dims[:-1], dims[1:]))
            self.out = LipschitzLinear(dims[-1], len(dmax), zero=True)
            self.register_buffer("dmax", torch.tensor(dmax))

        def forward(self, phi):
            x = phi
            for layer in self.layers:
                x = nn.functional.silu(layer(x))
            return self.dmax * torch.tanh(self.out(x))  # degrees

        def lipschitz_bound(self):
            b = nn.functional.softplus(self.out.c)
            for layer in self.layers:
                b = b * nn.functional.softplus(layer.c)
            return b

    return Residual()


def export_npz(net, path: Path, meta: dict) -> None:
    import torch

    with torch.no_grad():
        mats = [(l.scaled_weight().cpu().numpy(), l.bias.cpu().numpy()) for l in list(net.layers) + [net.out]]
    arrays = {f"W{i}": w for i, (w, _) in enumerate(mats)} | {f"b{i}": b for i, (_, b) in enumerate(mats)}
    np.savez(path, dmax=net.dmax.cpu().numpy(), n_layers=np.array(len(mats)), meta=np.array(repr(meta)), **arrays)


class NumpyResidual:
    """Torch-free forward pass of an exported residual network."""

    def __init__(self, path: Path) -> None:
        d = np.load(path, allow_pickle=False)
        n = int(d["n_layers"])
        self.W = [d[f"W{i}"].astype(np.float64) for i in range(n)]
        self.b = [d[f"b{i}"].astype(np.float64) for i in range(n)]
        self.dmax = d["dmax"].astype(np.float64)
        self.meta = str(d["meta"])

    def __call__(self, phi: np.ndarray) -> np.ndarray:
        x = np.asarray(phi, dtype=np.float64)
        for W, b in zip(self.W[:-1], self.b[:-1]):
            x = W @ x + b
            x = x / (1.0 + np.exp(-x))  # SiLU
        return self.dmax * np.tanh(self.W[-1] @ x + self.b[-1])
