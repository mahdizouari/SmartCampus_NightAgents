# SmartCampus AI — 3-Model Head-to-Head Comparison

- **Evaluated at:** 2026-12-14T17:06:38Z | **Cases per model:** 30 + `EVAL-CORR-01`

| Model | Composite (/100) | Fallbacks | Hal Rate | Exact Match | Faithfulness | Relevance | FR-Only | Follow-Up | Correction | Avg ms |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `qwen3:8b` | **77.9** | 2 | 0.0% | 60.0% | 0.816 | 0.7831 | 96.67% | 80.0% | PASS | 23330.9 |
| `smartcampus-qwen-v4.1` | **73.23** | 2 | 6.67% | 53.33% | 0.7563 | 0.7913 | 96.67% | 73.33% | PASS | 36669.0 |

## Language: `arabizi`
| Model | Exact Match | Hal Rate | Faithfulness | Relevance | FR-Only | Avg ms |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `qwen3:8b` | 57.14% | 0.0% | 0.7857 | 0.7071 | 85.71% | 35044.6 |
| `smartcampus-qwen-v4.1` | 42.86% | 14.29% | 0.6429 | 0.7071 | 85.71% | 44999.9 |

## Language: `tunisian_derja`
| Model | Exact Match | Hal Rate | Faithfulness | Relevance | FR-Only | Avg ms |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `qwen3:8b` | 50.0% | 0.0% | 0.6833 | 0.6889 | 100.0% | 18553 |
| `smartcampus-qwen-v4.1` | 33.33% | 0.0% | 0.6583 | 0.6597 | 100.0% | 35529 |

## Language: `french`
| Model | Exact Match | Hal Rate | Faithfulness | Relevance | FR-Only | Avg ms |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `qwen3:8b` | 66.67% | 0.0% | 0.9 | 0.8833 | 100.0% | 15523.8 |
| `smartcampus-qwen-v4.1` | 66.67% | 0.0% | 0.9 | 0.8833 | 100.0% | 25627.8 |

## Language: `english`
| Model | Exact Match | Hal Rate | Faithfulness | Relevance | FR-Only | Avg ms |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `qwen3:8b` | 40.0% | 0.0% | 0.72 | 0.65 | 100.0% | 23673.4 |
| `smartcampus-qwen-v4.1` | 40.0% | 20.0% | 0.64 | 0.79 | 100.0% | 33636 |

## Language: `arabic_fusha`
| Model | Exact Match | Hal Rate | Faithfulness | Relevance | FR-Only | Avg ms |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `qwen3:8b` | 83.33% | 0.0% | 0.98 | 0.9767 | 100.0% | 21964.5 |
| `smartcampus-qwen-v4.1` | 83.33% | 0.0% | 0.94 | 0.93 | 100.0% | 41658.5 |

