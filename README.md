# Daily workflow clock

Generic GitHub environment-timer dispatcher. The repository contains no target account credentials or task results. A target repository address and an SSH deploy key are stored as encrypted Actions Secrets.

The workflow uses protected environment wait timers. `probe` waits one minute and performs a bounded self-dispatch check. `bootstrap` is configured once for the first nominal time. `daily` waits 1,435 minutes; a bounded alignment step then reaches 20:35 in Asia/Shanghai. Retry jobs use 60- and 120-minute environment waits. Clock jobs stop at the nominal day's 23:00 deadline.

The runner is allocated after environment protection permits the job. Environment waiting is not billable. The short alignment step runs on a standard public-repository runner. The target task runs privately under its existing billing allowance. See [GitHub environment timers](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments#wait-timer) and [Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions).

Required environments: `daily-clock-probe` (1 minute), `daily-clock-bootstrap` (initial calculated delay), `daily-clock-daily` (1,435 minutes), `daily-clock-retry-60` (60 minutes), and `daily-clock-retry-120` (120 minutes).

Required Secrets: `CLOCK_REPO_URL` (SSH address of the one private target repository) and `CLOCK_SSH_KEY` (an isolated write-enabled deploy key for that repository only). The clock's built-in `GITHUB_TOKEN` can dispatch future clock runs in this repository; it is not a personal account token.

The dispatcher modifies only `clock/dispatch.json` in the target repository. That path must trigger the target workflow. A successful clock dispatch is not evidence that the target task completed; the private workflow must verify its own result.

To stop the clock, disable its workflow and cancel its waiting or running workflow runs. Revoke the deploy key in the target repository to remove the cross-repository connection.
