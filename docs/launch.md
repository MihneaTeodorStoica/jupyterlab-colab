# Launch plan: 1,000 genuine GitHub stars

The objective is to attract people who actually benefit from the extension. 1,000 stars is a stretch goal, not a forecast or a promise. Prioritize a trustworthy first-use experience over vanity metrics.

## Repository audit (18 December 2026)

| Area | Observed | Next action |
| --- | --- | --- |
| README | Detailed operational instructions, but no visual demo or clear value proposition above the fold | Lead with local workflow + remote compute; retain safety and recovery in a linked user guide |
| Packaging | Python and frontend versions both 0.2.0; Python >=3.12, JupyterLab >=4.7,<5; Linux classifier; wheel declares frontend, server configuration and kernelspec | Test installed wheel in isolated environments; confirm package metadata and supported versions |
| Release | [v0.2.0](https://github.com/MihneaTeodorStoica/jupyterlab-colab/releases/tag/v0.2.0) is published; its [workflow](https://github.com/MihneaTeodorStoica/jupyterlab-colab/actions/runs/49572105855) reported successful build, Python tests, distribution checks and publish | Do not republish the same version; validate a fresh install and use the next version for a new release |
| Current main | Compared with the successful release commit, main adds LICENSE and modifies package metadata; no test or implementation files changed in that comparison | Rebuild/check this revision before the next release |
| Tests | 14 Python test modules plus local fixtures, five Galata/Playwright spec files. Cases cover consent, access controls, runtime lifecycle, kernel state, mirror conflicts and terminals | Run both suites, add PR checks in a follow-up, and keep live smoke checks separate |
| Documentation | No separate user/developer guides or launch assets existed in the audited tree | Keep the user guide, contributing instructions and demo plan current |
| Discovery | Repository metadata had 0 stars/forks, no topics and no homepage at audit time | Improve GitHub topics and repo description after review |

Evidence: release run job and step conclusions were inspected; the test source and packaging configuration were reviewed. Neither the browser suite nor a fresh live Colab session was executed as part of this documentation audit. Successful release CI is not evidence of live provider access. The PR contains documentation only and does not change application behavior or introduce a new release.

## Release gates

Before the public launch, fill in a checklist with date, commit/version, environment, actual observations and links to redacted evidence. Do not mark anything passed without running it.

- [ ] Fresh wheel install on Linux/Python 3.12 and 3.13, confirm JupyterLab, extension and kernelspec detection.
- [ ] Run Python suite, build distributions and check metadata on current revision.
- [ ] Run Chromium Playwright suite; review failed screenshots and logs.
- [ ] Check current Google Colab terms and FAQ, account requirements, managed runtime restrictions, pricing and usage limits. Stop if your intended mode is not permitted.
- [ ] Live sign-in with authorized account; cancel a consent dialog and ensure no runtime was allocated.
- [ ] Select an eligible folder and connect to a CPU runtime; execute an elementary cell and check state across cells.
- [ ] Where permitted and available, allocate a GPU and verify actual hardware with `nvidia-smi`; never promise a free GPU or specific model.
- [ ] Read a local synthetic CSV remotely, write a result back, verify contents locally. Exercise edits in both directions and conflict resolution with disposable files.
- [ ] Open a Colab Python File and verify script/selection execution; test terminal access separately (record denial rather than claiming success).
- [ ] Test disconnect and reconnect, and confirm explicit release of all clients and VM. Check for remaining provider runtimes and charges; do not retry an uncertain execution blindly.
- [ ] Have 3–5 independent users try documented install and core workflow; collect failure reports and fix blockers.
- [ ] Record genuine demo and screenshots using the [storyboard](demo-storyboard.md). Publish only demonstrated claims. Review README links, privacy and limitations.

## Distribution sequence

| When | Action | Objective |
| --- | --- | --- |
| Before launch | Merge reviewed docs; complete gates; add demo above the fold | Convert visitors into informed users |
| Week 1 | Share with Jupyter community (Discourse), relevant Python/Jupyter subreddits where self-promotion is permitted, and ML peers | Early testers and useful feedback |
| Week 2 | Polish onboarding using feedback; post a Show HN with actual demo and technical explanation | Reach developer audience beyond Jupyter |
| Weeks 3–4 | Request inclusion in relevant active awesome lists and extension catalogs, following contribution rules; pitch useful updates to Python/ML newsletters | Durable discovery |
| Ongoing | Triage reproducible issues; publish meaningful releases; reply to questions; write one technical article about local/remote file sync | Retention and search traffic |

Verify each community's current rules before posting. Do not cross-post identical promotional messages, solicit reciprocal stars, buy engagement or automate outreach. Do not post on behalf of reviewers without their approval.

### GitHub metadata (maintainer checklist)

Suggested description: **Use Google Colab compute from local JupyterLab notebooks, scripts and terminals.**

Suggested topics: `jupyterlab`, `jupyterlab-extension`, `google-colab`, `colab`, `jupyter`, `python`, `remote-kernel`, `gpu-computing`, `machine-learning`, `file-sync`.

Pin the repository on your profile if this is a flagship project. Metadata changes aren't part of the PR; apply them after review.

### Draft launch copy (publish only after validation)

**Show HN title:** Show HN: JupyterLab Colab – local notebooks with Google Colab compute

**Post:** I wanted to work in my local JupyterLab project without moving my whole workflow into the Colab website. I built an extension that exposes Colab as a kernel and mirrors eligible project files. It also includes runtime management, a linked script console and provider-dependent remote terminals.

It's currently intended for single-user Linux setups (Python 3.12+, JupyterLab 4.7+). Colab controls hardware, access and quotas. Project files can be uploaded, so use a non-sensitive folder. The repository includes installation, limitations and the automated test setup.

Repo: https://github.com/MihneaTeodorStoica/jupyterlab-colab

I'd appreciate feedback on installation, file synchronization and runtime lifecycle, especially from people with different Linux setups.

Add the actual tested version, demo link and any known live issues before posting. For the Jupyter community, focus on extension integration and ask for technical feedback instead of pitching a star target.

## Track progress

Record weekly: stars, unique visitors and clones (GitHub traffic, when available), PyPI downloads (not unique users), issue response time, independently confirmed installations and common onboarding failures. Use the data to fix bottlenecks rather than treating downloads as active usage.

Illustrative milestones: 16 stars / first independent feedback; 100 / repeated installs; 250 / ecosystem discovery; 500 / consistent referrals; 1,000 / broader adoption. These are goals with no predicted dates. If 1,000 visitors produce 50 stars (5% hypothetical conversion), reaching 1,000 would need roughly 20,000 visitors at that rate. Measure actual conversion instead.

Do not collect private user account or runtime telemetry for this goal. Public metrics, opt-in feedback and aggregate repository traffic are sufficient.
