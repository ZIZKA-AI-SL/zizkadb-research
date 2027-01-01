# ZizkaDB research

Experiments, raw results and paper sources about ZizkaDB, kept apart from the product repositories.

| Folder | Paper | Tests |
|---|---|---|
| [`paper2/`](paper2) | *An Agent-Native Compliance Database: Verifiable Records, Erasure and Oversight for AI Agents under the EU AI Act, DORA and GDPR* (2026), [arXiv:2612.49247](https://arxiv.org/abs/2612.49247), [doi:10.5281/zenodo.25772018](https://doi.org/10.5281/zenodo.25772018) | ZizkaDB at commit `caec1c7` (main plus the verifier and keyword-search fixes the experiments found), the managed cloud and Enterprise |

The first paper (*Tamper-Evident Causal Records for LLM Agents*, [doi:10.5281/zenodo.25532384](https://doi.org/10.5281/zenodo.25532384)) keeps its scripts where it cites them: [`scripts/paper`](https://github.com/ZIZKA-AI-SL/ZizkaDB/tree/main/scripts/paper) in the ZizkaDB repository.

## Cite

> Talpur, M. A. A. (2026). *An Agent-Native Compliance Database: Verifiable Records, Erasure and Oversight for AI Agents under the EU AI Act, DORA and GDPR* (Version 1.0). Zenodo. [https://doi.org/10.5281/zenodo.25772018](https://doi.org/10.5281/zenodo.25772018). arXiv: [2612.49247](https://arxiv.org/abs/2612.49247)

```bibtex
@misc{talpur2026agentnative,
  author    = {Talpur, Mir Arshad Ali},
  title     = {An Agent-Native Compliance Database: Verifiable Records, Erasure and Oversight for AI Agents under the EU AI Act, DORA and GDPR},
  year      = {2026},
  publisher = {Zenodo},
  version   = {1.0},
  doi       = {10.5281/zenodo.25772018},
  url       = {https://doi.org/10.5281/zenodo.25772018},
  eprint    = {2612.49247},
  archivePrefix = {arXiv},
  primaryClass  = {cs.AI}
}
```

Each experiment records, on the first line of its result file, the ZizkaDB commit it ran against and this repository's commit.

The scripts are AGPL-3.0-or-later, like ZizkaDB. The papers and results are CC BY 4.0.
