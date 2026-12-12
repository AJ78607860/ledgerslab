# Promoting verified work to production

Agent pull requests target `staging`. Once two independent reviews pass and
repository CI is green on the exact verified commit, the runtime uses the
Ledger's Lab app to squash-merge that commit into `staging`. It keeps a single
pull request open from `staging` to `main`:
**Promote staging to production**. Further merges into `staging` update that
same pull request.

Before a maintainer can merge the promotion pull request, `main` requires one
approving review and a passing `tests` check. Someone other than the person who
made the most recent push to the pull request must approve that push.

If you merge into `staging` by hand, GitHub treats you as the most recent
pusher on the promotion pull request, so your approval cannot satisfy that
rule. Another eligible maintainer can approve it, or you can wait for the next
agent merge into `staging`. That merge is made by the Ledger's Lab app, so the
app becomes the most recent pusher and you can approve the updated pull request.

The runtime can never merge into `main`: its GitHub client only allows merges
into `staging`. A maintainer must merge the promotion pull request to release
verified work to production.
