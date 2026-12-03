# Changelog

Release notes for [yaaf](https://github.com/dominicplouffe/yaaf). One release per week, written in
the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) form and numbered by the chairman's
rule.

A week is seven days counted from Thursday 1 October 2026: 1 to 7 October, 8 to 14 October, and so
on. Each release is dated by the last day of its week. The number a release gets is arithmetic, not
judgement: six or more changes bump the minor version and reset the patch, five or fewer bump the
patch, and a week with no changes gets no release and the number does not move.

Every counted change has exactly one entry below, and the pull request number or commit SHA the
count was made from is the link at the end of that entry. Count the entries in a section and you
have that week's change count, and therefore its version. [Notes on method](#notes-on-method) at the
end says how the counting is done and where the week boundary falls.

| Release | Week | Changes | In one line |
|---|---|---|---|
| **0.9.0** | 26 Nov - 2 Dec 2026 | 65 | A paused project answers, the month never goes above the job, and what you talk about is yours to decide |
| **0.8.0** | 19-25 Nov 2026 | 11 | The project home draws its numbers as gauges, and the chat reads like a chat |
| **0.7.0** | 12-18 Nov 2026 | 9 | The dashboard opens from the command line, a quick project starts from one brief, and yaaf has a new look |
| **0.6.0** | 5-11 Nov 2026 | 21 | Each data source tool needs your permission, projects get mailboxes, and yaaf runs on your own desktop |
| **0.5.0** | 29 Oct – 4 Nov 2026 | 23 | One honest meter for what a run costs, and runs that stop being cut short |
| **0.4.0** | 22–28 Oct 2026 | 34 | Any model provider, one provider chosen for the install, and an inbox whose buttons do something |
| **0.3.0** | 15–21 Oct 2026 | 7 | A confirmed brief holds a change of direction, and the boardroom shows what you have not read |
| **0.2.0** | 8–14 Oct 2026 | 11 | People sign in, the admin token goes, any harness runs a seat, and the Deliverables tab stops falling over |
| **0.1.1** | 1–7 Oct 2026 | 4 | Cheaper Opus, a connector that survives an address change, and a CEO that can open a task |
| **0.1.0** | none | none | The starting point: the last commit before 1 October 2026 |

Releases are listed newest first.

## [0.9.0] - 2026-12-02

### Added

- A model client can now set the coding-reviews switch through `project_configure` with `set_coding_reviews`. The call shows a preview and waits for the confirm, then reaches the same route as the admin screen. The MCP surface declares the route. ([cc81f8f](https://github.com/dominicplouffe/yaaf/commit/cc81f8fa9))
- A teammate can claim the next ready team task while its lead holds one, or wrote that task's test. yaaf wakes one idle teammate for it, and never someone from another team. ([3d41733](https://github.com/dominicplouffe/yaaf/commit/3d41733e2))
- New Project fills in the team a plugin kind declares. A project that moved to another plugin version now says so in its daily brief. The Founder can draft a project of a plugin kind and checks the kind's own rules. ([PR #167](https://github.com/dominicplouffe/yaaf/pull/167))
- An operator can move a running project onto another version of its plugin, with `yaaf plugins move PROJECT [VERSION]` or the project's Plugins settings page. `yaaf plugins list` now shows each version's release, tag and project count. ([PR #164](https://github.com/dominicplouffe/yaaf/pull/164))
- yaaf can now install a new kind of project from a GitHub repo. Run `yaaf plugins install <url>` as the instance admin and yaaf checks the plugin, then offers the kind in New Project. The plugin decides things only, because it runs in a sandbox with no network and no secrets. ([PR #161](https://github.com/dominicplouffe/yaaf/pull/161))
- A team can now read every environment with `releases_list`. It can write one with `environment_set`, so a fix to a deploy command no longer waits for the chairman to type it into Settings. `preview` needs no approval, and the runner refuses a deploy command that nothing vouches for. ([76d379b](https://github.com/dominicplouffe/yaaf/commit/76d379bc2))
- New Project can now set a job budget: one sum for the job, spread to its deadline, with a reserve kept for the hand-in. The quality bar is now read from the brief instead of picked from four cards. A Code Factory can start from a repo with something to build on it. ([PR #159](https://github.com/dominicplouffe/yaaf/pull/159))
- A Code Factory can now hold a coding key apart from the credential that pays for its talking, with `yaaf set-coding-key` or Settings → Money. The seats whose role is granted the repo code with that key. A factory does not start without a coding key. ([PR #158](https://github.com/dominicplouffe/yaaf/pull/158))
- A Code Factory now has its own Settings section for its GitHub repo, its push key and its environments, apart from Slack and webhooks. ([PR #156](https://github.com/dominicplouffe/yaaf/pull/156))
- The author of a hidden scenario now reads why the scenario failed, once for each change. A challenge seat can retire a scenario with a reason, with `scenario_retire`, and the CEO is told. Builders still see only the count. ([79e10f3](https://github.com/dominicplouffe/yaaf/commit/79e10f3ee))
- Every seat now reads the requirements its work serves, in its context and through the `requirements` tool. A hidden scenario must quote three words of its requirement, and one that cannot is refused with the requirement's text. An assist that asks the chairman's yes on a change now carries that change. ([ed468ca](https://github.com/dominicplouffe/yaaf/commit/ed468ca51))
- yaaf has a fourth kind of project, `code_factory`: software built from an empty repo to a first version people use, then kept on a weekly rhythm. It brings seven seats, three crews and two example specs, one that builds a booking app and one that keeps an existing repo. ([PR #147](https://github.com/dominicplouffe/yaaf/pull/147))
- yaaf now reads each line of the chairman into one of six kinds: order, approval, hold, question, venting or info. In the boardroom the CEO acts only on an order or an approval that the reader is at least 0.6 sure of. Otherwise the server and the sandbox refuse every change, and the chairman's own click under the line overrules any reading. ([5b4b274](https://github.com/dominicplouffe/yaaf/commit/5b4b2743f))
- Messages now shows a room's conversations: the rooms, each room's conversations, and the open one read as chat with its read status. Each conversation carries how it ended, from `answered` and `handoff` to `waiting`, `stuck` or `frozen`, and `Needs attention` is the default view. ([PR #146](https://github.com/dominicplouffe/yaaf/pull/146))
- A Deliver project's home now leads with how close it is to done: the percentage done, a bar of the goals and the expected finish. One sentence says whether anything moves, each goal is a checklist row, and goals done over time sit against the date. `You, last 30 days` moves to Decisions. ([PR #143](https://github.com/dominicplouffe/yaaf/pull/143))
- Each credential the chairman promises is now a named need, not a sentence in the brief. The creation form shows `Before it starts: the access you promised`, with a card for each service, and tests a value before the project exists. An agent reports whether a key worked with `credential_report`, and a refusal turns the credential red on the home page. ([PR #142](https://github.com/dominicplouffe/yaaf/pull/142))

### Changed

- A requirement the chairman talks about in the boardroom is now his decision, in every run. The authority dial and a new dependency on it are refused while that conversation is open, and the answer names his line. His order closes the conversation. A question that lapses unanswered hands back its default. The CEO's plan view marks such a requirement as `his_to_decide`. A click on one of a question's options is read as his approval, in the Inbox, the boardroom, the command line and his model client. ([8d6e0cb](https://github.com/dominicplouffe/yaaf/commit/8d6e0cbc9))
- The `requirement_propose` tool text now says that `depends_on` takes a requirement's key, such as `R-01`, or its id, and that each must already be filed. The recorded catalog matches it, and the catalog self-test passes again. ([f061da8](https://github.com/dominicplouffe/yaaf/commit/f061da856))
- `deploy/update_single_server.sh` now waits for agent runs before it restarts. It counts the runs after the images are ready, so the check and the restart are seconds apart and a run is not reaped. `--wait <minutes>` sets the limit at 30 by default. `--wait 0` waits with no limit, and `--no-wait` restarts with runs in flight. Past the limit the update stops, and nothing restarts. ([873aded](https://github.com/dominicplouffe/yaaf/commit/873aded42))
- A repo seat now codes on the coding key only when a task woke it. Its messages, notices, answers and scenarios bill to the billing credential. Its reviews bill there too, unless the chairman turns on `Review code with the coding key too` under Settings, then Money, then Coding key. The money page now names the seats that code with the key and says which credential the rest uses. `coding_reviews` defaults to off. ([a43c6a2](https://github.com/dominicplouffe/yaaf/commit/a43c6a2f9))
- The capacity forecast now shares open team tasks across the seats that may take them, and not onto the lead alone. It puts each task on the least-loaded seat, which is the lead or a running employee on that team who did not write the task. A team with no lead stays unowned. ([76a72a3](https://github.com/dominicplouffe/yaaf/commit/76a72a3a8))
- A team task no longer goes to a teammate when the team has no lead. yaaf reports the missing lead and elects one instead. ([6716cdf](https://github.com/dominicplouffe/yaaf/commit/6716cdfd3))
- The `directive_file` tool text now tells an agent to file any setting the chairman orders, at the number he wrote or in the message he answered. ([615877a](https://github.com/dominicplouffe/yaaf/commit/615877ae3))
- The CEO can file any setting the chairman orders, and not only the reporting cadence. The reply shows the old value beside the new one. A Sprint set up from now on allows 30 wakes per agent in an hour, up from 6. An existing Sprint keeps the number it stored, and the chairman can raise it. ([e41e38c](https://github.com/dominicplouffe/yaaf/commit/e41e38c34))
- A requirement check now runs on a fresh checkout of main made for that check alone, and every verdict names the commit it judged. A task that waits on another task or a change can now say so, and it goes back on the board when that work finishes. ([541e424](https://github.com/dominicplouffe/yaaf/commit/541e424d9))
- Project Settings now gives every section one shape. Brief, Money, Rules, Integrations, Housekeeping, People and Code Factory each have a page in a rail. A box finds a setting by what it holds. ([PR #163](https://github.com/dominicplouffe/yaaf/pull/163))
- The Founder can now draft a Code Factory that names its coding key, so the key no longer waits for the first turn. An autonomous factory also no longer asks the chairman to approve a change to its CI, or its first release. ([PR #162](https://github.com/dominicplouffe/yaaf/pull/162))
- An autonomous Code Factory now runs the deploy command its own seat wrote without an approval from the chairman. Under `approve_first` yaaf asks for the approval first. ([50cffef](https://github.com/dominicplouffe/yaaf/commit/50cffefa8))
- A Code Factory's home page now shows where the project is in its life, each change in flight with what it waits on, and each seat's live state. It also shows the cost against the cap and per merged change, and six delivery numbers. A change that waits only on the chairman has its own shelf, `pending_changes`, in the Inbox and the brief. ([PR #157](https://github.com/dominicplouffe/yaaf/pull/157))
- The recorded eval transcripts now carry the `thread_id` that a posted message returns, so the evals match the reply a seat receives. ([aacedc1](https://github.com/dominicplouffe/yaaf/commit/aacedc100))
- A reply is now filed under the line it answers. An agent's unthreaded line goes under the latest line addressed to it in that room. A room with no replies opens as its timeline, and every room has a Timeline chip. ([d027096](https://github.com/dominicplouffe/yaaf/commit/d0270963b))
- The Founder now sets up a Code Factory from "Describe it" to the end. Its draft fills the Tech Lead, and the repo name lands where Create reads it. ([PR #155](https://github.com/dominicplouffe/yaaf/pull/155))
- Each seat of a Code Factory now works in a checkout of its own, kept between its runs and started from the latest default branch. One seat no longer moves another seat's files. ([PR #153](https://github.com/dominicplouffe/yaaf/pull/153))
- A new Code Factory now works on its default settings from Create to its first merge. The form asks for the repo and makes it right after Create, with main protected. A box at a local address reads GitHub every minute for each open change, so it needs no webhook. ([PR #152](https://github.com/dominicplouffe/yaaf/pull/152))
- Messages now has `Unread by agent`: each agent's unread count and, from the dispatcher's own gates, why it has not read the mail. Picking an agent shows what it has not read across every room. The Agent inbox tab is gone, and its address opens this view. ([PR #148](https://github.com/dominicplouffe/yaaf/pull/148))
- The README now opens with the logo, badges and a real refusal, and then one table of what the server refuses. The commands, a trimmed rehearsal transcript, the features and the example specs follow. Every guide under `docs/` carries the same header and a way back. ([PR #145](https://github.com/dominicplouffe/yaaf/pull/145))
- Agents' mail is never held until midnight. Past the reading allowance, a wake that only reads messages now uses the daily runs instead of waiting for the refill at 00:00 UTC. An allowance of 0 still means that an agent reads on its next work wake. ([PR #144](https://github.com/dominicplouffe/yaaf/pull/144))
- Every project page now carries the same status line, in place of the box of prose above the page. A refusal in the boardroom now says in plain words what the CEO tried, that it did not happen, and where it would show up. Answering a note twice is now a quiet no-op. ([PR #140](https://github.com/dominicplouffe/yaaf/pull/140))

### Fixed

- Runs of a project with large skills start again. What a run may do now goes to the sandbox as a file, and not as one environment variable. The size of a project's skills no longer stops a container at start. A sandbox that cannot start is refused before Docker is asked, and is not retried. The chairman gets one alarm for the project in six hours. The boardroom says a broken session once per line of his, and says when the CEO cannot start. ([14f8071](https://github.com/dominicplouffe/yaaf/commit/14f807171))
- The month's plan is never above the budget for the whole job. A request for a month above it is refused, with the setting that does what was meant. The month moves with the job when it was matched to it. Start and Reopen refuse a project at or past a wall, in the sentence that names what to raise. The CEO's situation now carries `pauses_at`, which names the limit that stops the project. A paused project answers the chairman once per pause, in his thread, with why it paused and what starts it again. The project page, the review page and Slack get that reply. ([b52b15a](https://github.com/dominicplouffe/yaaf/commit/b52b15aed))
- The API no longer freezes while a name is resolved. The lookups that turn a name into its record now run off the event loop, so `/healthz` answers while the connection pool is busy. Before this change the watchdog restarted the server three times in one hour. ([0ba3508](https://github.com/dominicplouffe/yaaf/commit/0ba3508c6))
- An agent can now send the name the platform gave it. Requirements by key, changes by number, teams and colleagues by name, and rooms by kind all resolve on the way in. An evidence row with no task goes to the task its author holds. A CEO also wakes when any open requirement is its move. A work run that dies brings a recovery wake ten minutes later, and the next run reads the dead run's last words. ([337e01b](https://github.com/dominicplouffe/yaaf/commit/337e01b38))
- A refusal that only asks for a correction no longer ends the run. The answer now says `Not counted against this run: correct the call and make it again.`, and the run keeps its refusals. A rule still counts, such as who may act, a ceiling or an order. A platform fault does not count. A run that only loops on corrections stops after 20 in an hour. `depends_on` and `requirement_edges` now take a requirement's key or its id. ([9840d51](https://github.com/dominicplouffe/yaaf/commit/9840d517e))
- A plugin container can now write to `/scratch`. A plugin job that writes a temporary file, such as an `.xlsx` export, no longer fails with a permission error. ([PR #166](https://github.com/dominicplouffe/yaaf/pull/166))
- A plugin install with dependencies no longer fails with a permission error on its site directory. Installing the same commit again now runs every check again. ([PR #165](https://github.com/dominicplouffe/yaaf/pull/165))
- A requirement that passes again on a re-check keeps the day it was first met, and sends no notice. The burn-up and the velocity chart no longer move back. ([af54c00](https://github.com/dominicplouffe/yaaf/commit/af54c004e))
- A task reply now holds `blocked_on` only when the task waits on something. Other task replies keep their old shape. ([7c683c0](https://github.com/dominicplouffe/yaaf/commit/7c683c06e))
- A webhook no longer holds the event loop while it waits on the database, so the server no longer hangs while its container says `Up`. A server that stops answering now writes every thread's stack to the log and restarts. ([899d563](https://github.com/dominicplouffe/yaaf/commit/899d56388))
- The delivery hero card and the expected finish stay on the page when a project has many goals. A narrow block on the work bar hides its word or its key instead of cutting the label. ([PR #160](https://github.com/dominicplouffe/yaaf/pull/160))
- A line to the leads now starts a new conversation. It no longer goes under a lead's reply to the previous line. ([673fe61](https://github.com/dominicplouffe/yaaf/commit/673fe6146))
- The health command for a big repo now stays under the argument limit, so a large tree reports its health instead of `not measured`. A check now fetches the exact commit it was queued for. ([8eb7edd](https://github.com/dominicplouffe/yaaf/commit/8eb7eddbe))
- A factory's requirement is now judged only after the change that serves it has landed. A merge since the last ruling counts as work moved, so the requirement is judged again. ([ddcd8ef](https://github.com/dominicplouffe/yaaf/commit/ddcd8ef08))
- A change is not merged while a check suite on its head is still running. The CEO now sees merged work that waits to go out. Changing an upkeep rule rewrites its promise, and turning the rule off cuts it. ([1ba615a](https://github.com/dominicplouffe/yaaf/commit/1ba615abb))
- A seat can no longer sign a commit that another seat returned. A deploy run that dies now fails its release instead of holding every later release. The code-health ratchet now compares from where the branch left main. ([fffd2c0](https://github.com/dominicplouffe/yaaf/commit/fffd2c0b3))
- A merge call that returns a timeout is now read back from the pull request. A change GitHub merged is no longer reported as merged outside the platform. A check that never ran its command is run again. A builder is not woken for a change that waits only on others. ([4364068](https://github.com/dominicplouffe/yaaf/commit/43640682c))
- The chairman's yes to an assist that asks about a flag now answers the flag. A merge freeze lifts when he says yes. ([485782f](https://github.com/dominicplouffe/yaaf/commit/485782f07))
- A factory's task check now runs in the checkout of the seat that claimed the task. A requirement's acceptance test runs in the shared tree brought to the latest commit on main. The chairman's answer now lifts a freeze that a push around the platform raised. ([b69eb2e](https://github.com/dominicplouffe/yaaf/commit/b69eb2ee3))
- On a Settings page that holds several setup steps, the setup strip now offers to skip the step still open. It no longer acts on the first step, which was already done. ([ef5c475](https://github.com/dominicplouffe/yaaf/commit/ef5c47598))
- A Code Factory founded before the GitHub key existed now keeps the repo name it was given. yaaf makes the repo as soon as the key is saved. ([PR #154](https://github.com/dominicplouffe/yaaf/pull/154))
- Crew cards no longer take the height of the boardroom's chat layout. Each part of the card now carries its own class name. ([PR #151](https://github.com/dominicplouffe/yaaf/pull/151))
- A crew card now shows three teams and folds the rest into a `+N more` chip. One big crew no longer stretches every other card on the rail. ([PR #150](https://github.com/dominicplouffe/yaaf/pull/150))
- Crew cards now lay out as cards and not as centred buttons. In WebKit the chip lines no longer stretch into tall empty pills. ([PR #149](https://github.com/dominicplouffe/yaaf/pull/149))
- The boardroom now shows the turn in progress while a reply takes minutes. It shows the age of the turn, as in `Kit is working on images… · 4 min`. The typing flag is refreshed every 20 seconds, so a long turn no longer looks like a crash. ([217a37e](https://github.com/dominicplouffe/yaaf/commit/217a37e7d))
- An expired bet can now be extended from its card in the Inbox, with a date and a reason. A link to a bet now opens List & bets on that bet, and an expired bet that waits on the chairman always has a card. ([PR #141](https://github.com/dominicplouffe/yaaf/pull/141))

### Security

- A deploy secret is now blanked before the run output is cut, so a secret split by the cut no longer shows its tail. On a Code Factory the Secrets picker now offers the reserved `deploy` and `preview` grants. ([46e7563](https://github.com/dominicplouffe/yaaf/commit/46e756390))

## [0.8.0] - 2026-11-25

### Changed

- **The review of a period shows a status, the plan against the actual numbers, and what did not go to plan.** Recurring work makes one row instead of thirty. Deliverables lists published work only, and the agent working files no longer show in the web app. A stall raises one alarm with its reason, not one alarm for each window. ([#131](https://github.com/dominicplouffe/yaaf/pull/131))
- **The project Inbox answers three questions in order.** It says what needs you, then whether the project is on track, then what is new. At most one banner shows, and it names the worst problem. Mode, autonomy and role moved off the page to Details and Settings. ([#132](https://github.com/dominicplouffe/yaaf/pull/132))
- **The CEO chat reads as one column of conversation.** A refused action now appears in the conversation at the moment it happens. A question shows under the message that asked it, with its buttons. A send that fails keeps your words and says so. One presence word says when the CEO will reply. Search covers the whole conversation. ([#133](https://github.com/dominicplouffe/yaaf/pull/133))
- **The project home draws each number with its limit.** The state of the project is gauges and charts now, not sentences. A status line marks the shut gate and the time when it opens. The new read-only endpoint `/observe/projects/{id}/vitals` carries the series, and the MCP project reader reaches it as `view=vitals`. ([#136](https://github.com/dominicplouffe/yaaf/pull/136))
- **The Runs page counts the day the way the limit counts it.** The day starts at 00:00 UTC. Each run sits in one lane: counted, given back, message read, check or chat. The page answers who used the day's runs, why each one woke and what went wrong. Plan readings stay for 30 days, so a refusal by Claude can say how full the shared window was. ([#137](https://github.com/dominicplouffe/yaaf/pull/137))
- **Each run in the Runs log that recorded a trace or a context has a labelled `Details` button.** The whole row opens the run as well, and a highlight on hover says so. ([#138](https://github.com/dominicplouffe/yaaf/pull/138))
- **`yaaf update` names the branch that it follows.** When that branch is not `main`, the command says how far `main` has moved and how to follow it. It never switches the branch for you. ([0171674e5](https://github.com/dominicplouffe/yaaf/commit/0171674e5))
- **A brief draft waits while your newest boardroom message asks a question.** A question is not a decision, so the CEO talks it through first. It gives the evidence and two or three directions side by side. It says its lean and puts one question to you. A reply to a question may run to 300 words. One draft covers one thing that you said. ([2e2ae09ca](https://github.com/dominicplouffe/yaaf/commit/2e2ae09ca))

### Fixed

- **The chat says `Can't reply` only when the CEO cannot reply.** A serious activity banner no longer turns the presence word into a refusal. That word shows only when the reply lane is held after three failed replies in ten minutes. ([#135](https://github.com/dominicplouffe/yaaf/pull/135))
- **The chat keeps its room on a phone.** The header holds one line, and the suggestions take one row that you can swipe. ([#134](https://github.com/dominicplouffe/yaaf/pull/134))
- **The out-of-runs banner appears only when a ready task cannot start.** The banner names the task, how long it waits and the setting that starts it sooner. A day that is spent with nothing ready shows a quiet line instead. ([#139](https://github.com/dominicplouffe/yaaf/pull/139))

## [0.7.0] - 2026-11-18

**No, nothing needs you.** Upgrade as usual. The upgrade applies two database changes by itself. Both of them add columns only, and no stored row needs a new value. You do not edit a file, set a value or learn a new form of a command. Two new things wait for you when you want them: `yaaf open` and `yaaf create-project --quick`.

**The count.** This release has 9 changes. The script scripts/count_changes.sh in the repository derives that count. The 9 counted pull requests and commits are linked below.

### Changed

- **The whole app has a new look.** There is a new wordmark, a new icon set, a new favicon and new tray icons. The typefaces are Public Sans and Brygada 1918. Both of them ship inside the app, so the app fetches no font from another site while you use it. The web app shows the new look once the update rebuilds it. The desktop icon changes on your next `yaaf setup`, and the old icon still works until then. ([#125](https://github.com/dominicplouffe/yaaf/pull/125))
- **Each result says how it was checked, and the plan chart draws the promised date in heavy ink.** In the latest results list on the project overview, a result now shows the label of its check beside it, when the app knows that check. The label is the check's own name. "Verified by yaaf" means the platform ran the task's own check and it passed. "Read by Dana" means that person read the result before it reached you. "Met by judgement" means no script can check the result, so a person judged it met. A result whose check is not settled yet shows the mark and no label. The promised date on the plan chart is a heavy ink line now, not a color-coded one. The words above it still say whether it was kept. Settled cards and trails take a double rule. The budget card uses the shared money meter, with the wall on it. ([#126](https://github.com/dominicplouffe/yaaf/pull/126))
- **The team's published files reach you in one roundup, and your own files reach you one by one.** Before, every published file made its own boardroom line and its own Slack post. On a busy project that was about 150 lines a day. A file now records who it was written for. Your files, and the files for a client or the public, are announced the moment they land, as before. The team's files arrive together once the work is quiet for 30 minutes, or after 3 hours at most. ([461ceec](https://github.com/dominicplouffe/yaaf/commit/461ceec64a966eaadacb93b18b13f5cd3c2297ea))
- **The CEO is told that a conversation spends no runs.** The text the CEO reads now says that only work wakes count. It says that talking to the chairman spends none of them, and that a run which changes nothing is given back. Your CEO stops treating a boardroom exchange as spending. ([8c6b00b](https://github.com/dominicplouffe/yaaf/commit/8c6b00b8986ac0f38761c9c26ff3aa36d89a238d))
- **The screenshots in the guides now show the current app.** The documentation gains 36 before-and-after screens of the new look. The ten screenshots of the app are made again from the current build. The product itself does not change in this one. ([#127](https://github.com/dominicplouffe/yaaf/pull/127))

### Added

- **`yaaf open` opens the dashboard from the command line.** The command reads the address from `YAAF_API`, else from `localhost` on `YAAF_API_PORT`, else from the default port. It asks the server first, so it stops with one line, "Is the server running?", and does not open a page that cannot load. On a Linux desktop with an app window it opens one, else it uses the default browser. `yaaf open inbox` opens one screen, and `yaaf open --print` prints the address only. ([#130](https://github.com/dominicplouffe/yaaf/pull/130))
- **A quick project starts from one brief, and the Founder asks its first question in seconds.** `yaaf create-project --quick "BRIEF"` founds a project with no interview. `--billing` names the credential that pays, and `--wait` stays until the project runs. The web app has the same thing as "Just start it". You reach it from **New project**, by choosing **Describe it**. The button is on the screen that opens, headed "Describe it, and yaaf drafts it". The button shows only before your first turn of the interview. The agent tools have `quick_project` and `quick_project_status`. A quick project gets no data sources, secrets, email, domains or repository. One credential pays every seat. The interview is faster too. The author measured the speed. The first question comes at about 16 seconds, not 84 to 97. A turn comes at about 30 seconds, not 160 to 180. No file in the repository records these times. ([a584dfb](https://github.com/dominicplouffe/yaaf/commit/a584dfbd533af8a9be41696b20549deab376e7ac))
- **Every task now says who its result is for, and yaaf counts the times you open a published file.** A task declares the team, you, or a client. The writer uses that to shape the result, and it never changes who is told. yaaf counts the opens of each file and keeps the first time. Each announcement quotes the file's own opening paragraph, so you read the answer before you open the file. The review page shows how long each reader's files run, and which of your files you opened. No word cap applies to a file. ([8a446e3](https://github.com/dominicplouffe/yaaf/commit/8a446e3859eaa95fbc47ae204fdf9d775f6aff69))

### Fixed

- **`yaaf create-project` gets past its own menu again.** After the draft, the menu offered `[c]reate it`, `[s]ay something` and `[q]uit`. That prompt stopped the command on current versions. It now calls the prompt directly, in four lines. ([#128](https://github.com/dominicplouffe/yaaf/pull/128))

## [0.6.0] - 2026-11-11

**Yes, three things need you.** First, if agents write through a data source, open **Settings → Data sources → Tools & permissions** and allow the tools they write with. A data source saved without a tool list is no longer unrestricted. Read tools keep their access. Write tools and tools yaaf cannot classify are refused until you allow them. Second, a script that runs `yaaf create-project SPEC` must now run `yaaf create-project --from-file SPEC`. Third, if you run the optional S3 artifact store, write `MINIO_ROOT_PASSWORD` and the matching `YAAF_ARTIFACT_S3_ENDPOINT`, `YAAF_ARTIFACT_S3_ACCESS_KEY` and `YAAF_ARTIFACT_S3_SECRET_KEY` into `deploy/.env` before you upgrade. Set those values first, then run `deploy/update_single_server.sh`. The update script never writes the password, and it starts the stack without the s3 profile. MinIO then does not start, and artifacts already stored in MinIO stop showing in the app. The default for `YAAF_API_HOST` also moved to 127.0.0.1. Set it if `yaaf-server` runs on the host and you reach the dashboard from another machine. The update applies the database changes itself.

**The count.** This release has 21 changes. The script scripts/count_changes.sh in the repository derives that count. The 21 counted pull requests and commits are linked below.

### Changed

- **A data source call now needs a permission for each tool, and only you can give it.** Every call goes through yaaf, and yaaf checks the tool's permission before it forwards the call. Read tools start allowed. Write tools and unclear tools start refused, and a refused call sends nothing to the source. The source's address and token no longer reach the agent sandbox, so an agent can no longer call a source directly. A source saved with a tool list keeps that list. A pending one-call grant closes, because a denied tool now fails every time. ([#120](https://github.com/dominicplouffe/yaaf/pull/120))
- **Work runs write their prompt cache for 5 minutes, not 1 hour.** A work run calls the model again within seconds, so the hour costs more than it saves. The resident chat keeps the hour. The same change holds a queued run until the plan's own reset time, instead of starting it into a refusal. ([50c2e41](https://github.com/dominicplouffe/yaaf/commit/50c2e41fc))
- **yaaf can email you when a CEO waits for your answer.** Two rules sit under **Rhythm & reporting**. **Email me when** chooses which notices may become mail, and the default is a CEO waiting on you. **Minutes to answer in the app** holds the request for 60 minutes and mails it only if it is still open. An answered or snoozed request is never mailed. ([699a8bb](https://github.com/dominicplouffe/yaaf/commit/699a8bb6d))
- **A Y in the top bar shows that yaaf runs and what waits.** `Y 13` counts decisions and unread messages from a CEO. yaaf highlights it when a decision will decide itself soon or a project hit its spending wall. It shows `Y ✕` when yaaf is down. A click opens the panel with every row linked to its screen. The tray icon carries the same answer, and a CEO message notifies you at most once every ten minutes. ([#115](https://github.com/dominicplouffe/yaaf/pull/115))
- **You can stop a Founder turn and correct what you sent.** The progress panel has **Stop and edit**. It cancels the turn, takes your last message back off the thread and puts it in the box, focused. Your corrected message replaces the first one. ([#114](https://github.com/dominicplouffe/yaaf/pull/114))
- **`yaaf create-project` now runs the Founder conversation from the terminal.** Give it a brief and the Founder drafts the project and asks its questions at the prompt. The round of questions appears during the turn, not after it. The menu writes the draft to a file, which `yaaf rehearse` tries first. ([#111](https://github.com/dominicplouffe/yaaf/pull/111))
- **The terminal now asks for the keys your agents need, and lists what is left to set up.** Each missing key is asked for with hidden input and stored for the hired roles that need it. Enter skips a key, and skipped keys are listed at the end with the command that sets them. Each unfinished setup step is printed with a link to the dashboard section that does it. ([#112](https://github.com/dominicplouffe/yaaf/pull/112))
- **The docs are rewritten, and the deployment gaps found while writing them are closed.** The docs folder keeps six pages: INSTALL, CONFIGURATION, DEPLOYMENT, ARCHITECTURE, PROVIDERS and CLI. The optional MinIO store has no default password now, and MinIO refuses to start without one. `deploy/deploy_single_server.sh` writes a random one. `deploy/update_single_server.sh` does not write one, so an upgrading box reads `MINIO_ROOT_PASSWORD` from `deploy/.env` first. MinIO publishes on 127.0.0.1 only. Its settings reach api and runner through `deploy/.env`, which is now read whole. `yaaf-server` listens on 127.0.0.1 by default, and the image sets 0.0.0.0 inside its own network. `yaaf backup`, `yaaf restore` and `yaaf rotate-master-key` are new. ([#109](https://github.com/dominicplouffe/yaaf/pull/109))
- **The change count no longer counts our own release commits.** The script now drops a mainline commit when it changes `CHANGELOG.md` and no file outside `CHANGELOG.md`, `pyproject.toml` and `yaaf/__init__.py`. A release pull request that also changes code still counts. The counts of the five earlier weeks do not move. ([#123](https://github.com/dominicplouffe/yaaf/pull/123))

### Added

- **The repository now carries the script that derives every version.** `scripts/count_changes.sh` prints each week's dates, its change count and the version that week gets. It reads the clone and nothing else, so a plain clone gives the same numbers with no token. ([#119](https://github.com/dominicplouffe/yaaf/pull/119))
- **One page shows what every provider, model and project cost.** **Settings → Spend** charts the install by day, week or month, in dollars or tokens, and its filters travel in the URL. The same answer comes from `yaaf spend` on any machine and from the MCP tool `spend_across`. ([#106](https://github.com/dominicplouffe/yaaf/pull/106))
- **A project can have its own mailbox.** Set the address, the SMTP and IMAP servers, the password and a list of people in **Settings → Email**. The CEO can email a finished deliverable and read the reply on the same address. Only the CEO sends or reads, and only to a listed address. The password never reaches an agent. ([#116](https://github.com/dominicplouffe/yaaf/pull/116))
- **A project whose work runs through email cannot start without its mailbox.** A brief that describes email sets the need. So does a checkbox on the new-project form, or a switch in **Settings → Email**. A listed sender may write first, up to 20 conversations a day. An inbound attachment is kept up to 10 MB, and the workspace gets a copy. ([#118](https://github.com/dominicplouffe/yaaf/pull/118))
- **yaaf now runs on your own desktop without Docker.** `yaaf up --host` runs each agent in a bubblewrap jail, and `deploy/install_desktop.sh` installs the rest. A new install listens on 127.0.0.1:24247 and serves the dashboard there. `yaaf signal` and `yaaf desk` put the waiting decisions in a status bar and a terminal. The Omarchy layer adds a panel, a menu and a shortcut. ([#108](https://github.com/dominicplouffe/yaaf/pull/108))
- **`yaaf describe` did not ship, and the command is `yaaf create-project`.** #110 brought the dashboard's Founder conversation to the terminal under that name. #111 renamed it before the release shipped, so the command an operator types is `yaaf create-project`. ([#110](https://github.com/dominicplouffe/yaaf/pull/110))
- **Each Founder turn now records where its time went.** The record covers CLI start-up, every model call with its tokens and thinking, and every tool. The server log gets one line per turn. `yaaf create-project --timing` prints the line, and the thread API returns it. ([#113](https://github.com/dominicplouffe/yaaf/pull/113))

### Fixed

- **The runner no longer reaps runs that wait for a worker.** It takes a run only when a free worker can start it. A run that waits for a worker keeps its place, and the runner no longer kills it first. ([#107](https://github.com/dominicplouffe/yaaf/pull/107))
- **A deliverable with an em dash in its name now downloads.** The download answered 500 because the header could not carry the character. The real name now travels as UTF-8, with an ASCII stand-in for older clients. ([#105](https://github.com/dominicplouffe/yaaf/pull/105))
- **The row menu is no longer cut off by its list.** It showed only its first item on the last row of a list, so Edit and Remove… were out of reach. It now shows every item, and it opens upward near the bottom of the window. Every row menu in the app gets the fix. ([#117](https://github.com/dominicplouffe/yaaf/pull/117))
- **The Deliverables page opens on Published, and menu items line up on the left.** Published is what was delivered, and All and Working are one press away. A link to a working file still finds that file. ([#104](https://github.com/dominicplouffe/yaaf/pull/104))
- **The sandbox image builds again with a newer playwright.** The image lacked a library that the new playwright's node needs, so the build stopped. The library now has its own layer, and the layers above it do not rebuild. ([fc13818](https://github.com/dominicplouffe/yaaf/commit/fc138184d))

## [0.5.0] - 2026-11-04

**One thing you can decide. Nothing you must do.**
A project keeps the run limits that it had when you created it.
On the default cards, that is a $2 cap on one run and a 30-minute run timeout.
The new $20 and 90 minutes apply to projects that you create from now on.
If your runs still stop before the work is done, change **Most one run may spend** and **Run timeout
(seconds)** in that project's Settings.
Nothing else needs you.
The update script applies the database changes.
You do not need a new credential.

**The count.** This release has 23 changes. The script `scripts/count_changes.sh` in the repository derives that count.

### Changed

- **Every provider now meters against the same budget.**
  A project keeps its monthly cap in tokens for every provider.
  A DeepSeek key and a Claude subscription that pay seats on one project now count against one
  ceiling.
  The screen shows the cost in dollars.
  A project that meters in dollars keeps its hard stop in dollars.
  The next entry replaced the conversion of dollar budgets into token caps before the release
  shipped. ([#81](https://github.com/dominicplouffe/yaaf/pull/81))
- **Mixed payers get an honest bill, and yaaf does not convert the two units.**
  The credential that paid a run now decides if dollars move.
  An API key books its real bill.
  A subscription books no dollars.
  On a dollar budget, yaaf counts a subscription seat at its own catalog price, and not at a guessed
  exchange rate.
  This replaces the conversion in #81, which was a guess.
  Cache reads change the tokens-per-dollar ratio approximately tenfold.
  Each project keeps the unit that it already used, and you can mix the two units in either
  direction. ([#82](https://github.com/dominicplouffe/yaaf/pull/82))
- **yaaf refuses a CEO message that you would need to read twice.**
  yaaf refuses a boardroom post over 150 words, or with a sentence over 30 words.
  The refusal says what to correct.
  The chat lane rewrites the message one time and sends the rewrite, so you always get an answer.
  This follows months of long answers to the rule "plain English, three sentences".
  One message had 206 words in two sentences.
  ([#87](https://github.com/dominicplouffe/yaaf/pull/87))
- **The review of the CEO obeys the same length limits as the boardroom.**
  ([#88](https://github.com/dominicplouffe/yaaf/pull/88))
- **The review is a status meeting. It starts with what was done, then holds the plan of the CEO to
  account.**
  The meeting opens on what actually closed, from the record.
  The CEO files a status report that gives what it bought, what went wrong, what is next, and the
  ask.
  Each item in the report must serve something open, and yaaf can refuse any section of the report.
  The next meeting opens on that list, marked item by item.
  yaaf refuses a claim of "done" against an open requirement.
  The levers sit under the ask, with what each one moved.
  You can reply, and the CEO answers you.
  On an Operate rhythm, the meeting happens at the roll.
  ([#89](https://github.com/dominicplouffe/yaaf/pull/89))
- **One number now tells you what needs you, and every screen says where the work stands.**
  Home is a portfolio.
  It shows the decisions that wait on you, each with its verb.
  Then it shows one comparable row for each project.
  The row gives state, one sentence, outcomes, the next date, and money against the plan and the wall.
  A project opens on its decisions.
  After that come outcomes against the promise, what changed, what is next, money, and results.
  A finished delivery appears in "what needs you" as a sign-off.
  Each approval now carries the recommendation of the CEO in one sentence.
  yaaf stores that sentence, and does not guess it from the case.
  ([#90](https://github.com/dominicplouffe/yaaf/pull/90))
- **yaaf now ships the DeepSeek V4 models, and it marks a retired model that still answers as
  retiring.**
  The health checklist used to tell you that a seat on a retired DeepSeek model "would be refused by
  the provider".
  At the same time, a check on the same key had the model answer every call.
  DeepSeek retired `deepseek-chat` and `deepseek-reasoner` on 24 July and moved to the V4 lineup.
  A name that yaaf removed from the list and that still answers is a retired alias that DeepSeek has
  not switched off yet.
  On the day that DeepSeek switches it off, every seat on it stops at once.
  The warning stays, and its statement is now true.
  ([#92](https://github.com/dominicplouffe/yaaf/pull/92))
- **The cap on one run is now $20, and not $2.**
  At $2, the cap stopped 1,224 runs across 35 projects that did useful work.
  That includes 31 of the 59 dead runs of one project.
  In the previous 45 days, an ordinary run cost cents.
  99% of healthy runs finished below approximately $7, and the largest cost approximately $13.
  The Full send card is now $50.
  A project that you already have keeps its own value.
  Change it in the Settings of that project.
  ([#96](https://github.com/dominicplouffe/yaaf/pull/96))
- **The run timeout is now 90 minutes, and not 30.**
  The 30-minute limit stopped 338 runs across 12 projects, and 90 of them stopped in one week.
  Of the runs that timed out and were retried, 142 then finished, usually in seven more minutes.
  Healthy runs have a median below one minute and a 99th percentile of 23 minutes.
  Full send goes from 60 minutes to 3 hours.
  The $20 cap on one run is what stops a run that loops.
  ([#97](https://github.com/dominicplouffe/yaaf/pull/97))
- **Model lists and prices stay current, and yaaf meters long prompts correctly.**
  Upkeep is on by default.
  When yaaf reads the key of a provider, it sets the price and the description for the model list of
  that provider.
  The picker shows the price, the context window, and if a model reasons.
  It hides the models that do not chat.
  Prices now include their long-prompt tiers.
  A call above the line of a tier now pays the higher rate, and not half of what it spent.
  That problem billed Grok, Gemini Pro and GPT-6 at their base rate.
  yaaf fills an empty model class on a provider that sells its own models from the key list, by price
  group, newest first.
  A filled class changes only when you press.
  ([#102](https://github.com/dominicplouffe/yaaf/pull/102))
- **Settings is rebuilt. It opens on what needs you, and a provider is green only after a key
  answers.**
  The Overview sorts what needs you by what it stops, and gives the correction beside each item.
  It shows what each class runs on for each provider, and when that key last answered.
  A provider reads Ready only when a key has answered since the last change to its value.
  An answer can be a test, the model list, a graded check, or a run that the key paid.
  Without an answer, the provider reads Untested.
  It reads Failing when the provider refused the key.
  `yaaf doctor` names a refused key.
  ([#103](https://github.com/dominicplouffe/yaaf/pull/103))

### Fixed

- **A seat move now shows every problem before Save, and it can set up web search in place.**
  The seat check used to stop at its first problem.
  Moving a seat to DeepSeek gave a credential error, then a price error, then a web search error, one
  refusal for each click.
  The check now reports all problems at once, with the kind of each one.
  It also offers the way out: a web-search backend and its key, tested with one real query.
  After that, the seat saves.
  ([#83](https://github.com/dominicplouffe/yaaf/pull/83))
- **A sandbox now imports its own files on its own Python, or the build stops.**
  Python 3.12 accepted one string that was split across an f-string field.
  The Python 3.11 in the sandbox image did not accept it.
  Because of that, every seat on yaaf's own loop died at import, and yaaf reported its container
  as stopped.
  The image build and a CI job now import every shipped file on the base image interpreter.
  ([#84](https://github.com/dominicplouffe/yaaf/pull/84))
- **A deliverable in the chat now opens the file, and the project card opens a switcher.**
  The "Deliverable published" link used to send you to the Roadmap, because the redirect read the
  path of the parent route.
  The same change corrects the old `/tasks`, `/spend` and `/reviews` links.
  A deliverable now opens in the reader above the conversation.
  The project card in the sidebar now opens a project switcher, and not the command palette with
  "project" typed in.
  ([#85](https://github.com/dominicplouffe/yaaf/pull/85))
- **The boardroom now answers the question that you just asked.**
  A CEO on a summarising provider kept answering the first question of the session, three times in
  one day.
  The cause was the compaction.
  yaaf compacted each long conversation onto the first user turn of the transcript, and the newest
  message survived only in the summary.
  yaaf now writes the summary on the message that it answers.
  It never summarises a conversation between turns.
  Past half of the model window, it starts again from the boardroom, which is its record.
  ([#86](https://github.com/dominicplouffe/yaaf/pull/86))
- **A Founder draft whose team has no employees no longer breaks the review form.**
  The form called `.join()` on a list that was absent, and stopped before the end, so you could not
  pick any roles.
  A draft that you already saved in that shape now loads too.
  ([#91](https://github.com/dominicplouffe/yaaf/pull/91))
- **yaaf now judges a report that you owe every morning on each morning, and the scorecard says what it
  counts.**
  One weekly review said "0 of 4 met, 1 carried forward" for a report that arrived before its 08:00
  deadline every day.
  Three of the four were cut versions of the same report that were still in the denominator.
  yaaf judged the fourth only when all its work closed, and a daily pipeline never does that.
  A cut requirement no longer rolls forward.
  A daily check now runs daily.
  The sentence names the item that it counted.
  ([#93](https://github.com/dominicplouffe/yaaf/pull/93))
- **The review page no longer says three things that are not true.**
  A meeting that opened before the record existed no longer shows "No cycle closed this period" above
  seven cycles that closed.
  "Met since last" now counts requirements, and not events.
  An Operate project no longer shows one met next to "0 met".
  yaaf re-counts frozen meetings during the upgrade.
  A week that the platform never checked now reads "closed without being checked", and not "closed
  missed".
  ([#94](https://github.com/dominicplouffe/yaaf/pull/94))
- **A cut obligation no longer raises a "missed" flag.**
  A cut is a decision, and not a miss.
  The weekly roll wrote a cycle result for cut standing requirements.
  Each of those results raised "owed every cycle and cycle N closed without it".
  That gave 21 flags in seven weeks for three cut versions of one report.
  ([#95](https://github.com/dominicplouffe/yaaf/pull/95))
- **A brief that you confirm after the last requirement came true now reopens the project, and the
  boardroom keeps your question.**
  yaaf used to refuse "change of plans" to a finished project as self-growth.
  The notice pointed at a desk that held nothing under the plan authority of the CEO.
  The chat session that replaced it filed your question as history.
  A confirmed brief now lifts the freeze.
  A proposal that the CEO cannot accept lands on your desk.
  yaaf owes you an answer to a chairman line that has no answer after it, read or not.
  ([#99](https://github.com/dominicplouffe/yaaf/pull/99))
- **A recall of an agent now clears the stand-down condition that it overrules.**
  A recalled writer was stood down again three seconds later by a condition that had already fired.
  That happened twice in one day.
  At the same moment, the CEO told the chairman that the writer was at work.
  yaaf now keeps a condition that the CEO has already moved to the end of the new job.
  ([#100](https://github.com/dominicplouffe/yaaf/pull/100))
- **The Recover check now grades any report that is written under `out/`.**
  The refusal tells the model to write under `out/`, but it does not name a file.
  The grader accepted only `out/report.md`, a path that no prompt named.
  Because of that, every model failed a check that it had done correctly.
  ([#101](https://github.com/dominicplouffe/yaaf/pull/101))

### Removed

- **The TypeScript build cache is no longer in the repository.**
  A source checkout showed a changed file after every build.
  The next build creates the cache again.
  ([#98](https://github.com/dominicplouffe/yaaf/pull/98))

## [0.4.0] - 2026-10-28

**You must do nothing on an existing install.**
Every seat keeps the model, the harness and the price that it already used.
The provider change comes with a migration that keeps those values.
An install that never chose a provider behaves as it did before.
Two things become possible, and you do not have to do them: connect more providers, and name a
web-search backend.
The update script applies the database changes.

**The count.** This release has 34 changes. The script `scripts/count_changes.sh` in the repository derives that count.

### Added

- **Every part of yaaf can now run on any model provider.**
  A seat can run on the Claude Agent SDK or the Claude CLI.
  It can also run on yaaf's own loop against the Anthropic API or any OpenAI-compatible API.
  The compatible APIs include DeepSeek, OpenRouter, Kimi, Qwen, Mistral, Grok and a server of your
  own.
  A seat can also run on the Codex CLI, the Gemini CLI or OpenCode.
  yaaf meters every one of them against the project's own cap.
  A role names a tier, and the lineup of each provider has that tier.
  Settings → Providers holds the keys and shows what each provider can run.
  A provider check tells you if a model really answers before you put a seat on it.
  A provider whose API cannot search needs a search backend before a role that uses the web can run
  there.
  The backend can be Brave or Tavily, with your key, and yaaf prices each query into the run.
  A credential that keeps failing moves to its backup.
  The daily upkeep pass of the install can keep prices and model lists current.
  ([#67](https://github.com/dominicplouffe/yaaf/pull/67))
- **A page that you open every day is now one click away, and a new project has a setup checklist.**
  You can pin any Details tab, Activity view, Settings section or single file under the pages of the
  project.
  Deliverables comes pinned.
  You can pin up to five items for each person.
  yaaf saves them on your account, and you can open them with G and then 1 to 5.
  The Inbox of a new project lists the six things that it needs: model key, brief, data sources,
  secrets, integrations and people.
  The state of the project ticks off each one.
  You cannot skip the key step.
  Settings moved to its own address, and the old links redirect.
  ([#72](https://github.com/dominicplouffe/yaaf/pull/72))
- **One seat can now change its model, effort or harness after the project exists.**
  Before this change, that work needed a new role version for the whole team, or a new team.
  The change applies from the next run of that agent.
  yaaf refuses a seat that cannot run, and leaves it as it was.
  ([#73](https://github.com/dominicplouffe/yaaf/pull/73))
- **The Founder now interviews in rounds until it assumes nothing, and each question comes with its
  recommendation already selected.**
  Each question arrives with an answer already selected, and with what that answer changes.
  It shows every question whose prerequisites are settled.
  One button agrees with a whole round, so the draft stays a draft and does not feel like an
  interrogation.
  ([971d062](https://github.com/dominicplouffe/yaaf/commit/971d06270))

### Changed

- **The install can now pay where a project does not, and its defaults serve every seat.**
  The install gets its own model and harness settings.
  The credential that the install already uses for the Founder also pays any seat whose provider no
  project credential pays.
  A seat uses its own override first, then its role, then the defaults of the install.
  The install defaults are what an install already had.
  ([#78](https://github.com/dominicplouffe/yaaf/pull/78))
- **One provider now serves the install: roles carry the effort, and the install carries the model
  and harness.**
  The shipped role library no longer names a model, so the default of the install decides.
  Settings → Models names the model and the harness.
  The Roles page no longer has a model control.
  The Money card of the project names the provider that pays.
  The key of the platform pays the runs of a keyless project, and never its billing.
  A borrowed key never pays the seats of a project.
  ([#79](https://github.com/dominicplouffe/yaaf/pull/79))
- **The seat editor now names a provider that the project does not pay as soon as you pick a model on
  it. It also puts the way out where Save was.**
  Before this change, the refusal came at Save, and that screen gave you no way forward.
  ([#76](https://github.com/dominicplouffe/yaaf/pull/76))
- **The seat picker now lists every provider, marks the ones that the project does not pay, and pays
  one with a single press.**
  If you choose a model there, the way out opens in place.
  Pick a credential that the install holds, and press Connect & save.
  yaaf pays the provider and moves the seat together.
  The server checks are the same.
  Only the round trip is gone.
  ([#77](https://github.com/dominicplouffe/yaaf/pull/77))
- **That way out now pays the project's own provider again.**
  The install provider is the default that a project falls back on.
  A quiet secondary link opens it, so yaaf does not demand it of every seat.
  ([#80](https://github.com/dominicplouffe/yaaf/pull/80))
- **A project is a team at work. The wall of tabs is now a few pages, and each page answers one
  question.**
  The detail is inside the page, and not beside it.
  ([#61](https://github.com/dominicplouffe/yaaf/pull/61))
- **The home of a project is its Inbox, and the Team page now holds up with large teams.**
  ([#63](https://github.com/dominicplouffe/yaaf/pull/63))
- **Data and credentials are now two pages that a person can read.**
  Under Connections, each data source and each secret is one line.
  You change them in a drawer.
  An access map shows what can read what.
  Values are plain, and the health of a data source is in words.
  When you rotate a key, yaaf now keeps the grants that the key had.
  ([#64](https://github.com/dominicplouffe/yaaf/pull/64))
- **Setup & health advice is now plain and actionable, and yaaf does not repeat it.**
  A suggestion names the item to change, and when you put it away, it stays away.
  ([#60](https://github.com/dominicplouffe/yaaf/pull/60))
- **A brief draft now shows what it changes, and not the whole brief again.**
  ([#59](https://github.com/dominicplouffe/yaaf/pull/59))
- **An Operate project no longer has a delivery date, because its work repeats and does not finish.**
  ([#55](https://github.com/dominicplouffe/yaaf/pull/55))
- **Done, Approve and Noted now act on the first press, and the note is optional beside them.**
  A note on a Done used to be a second click, because you had to skip a text box.
  A refusal still asks why, because the CEO re-plans from that answer.
  ([fd848cc](https://github.com/dominicplouffe/yaaf/commit/fd848ccaf))
- **Each decision is now one button that names its outcome: Done, Raise to 60, Approve $199 or
  Noted.**
  An arrow beside the button serves a yes that needs words or a no that needs a reason.
  It opens a labelled box in place of the row.
  ([b869d56](https://github.com/dominicplouffe/yaaf/commit/b869d5683))
- **The "no" of an assist request is now called Not done, and not `Couldn't`.**
  In most cases you chose not to do the task, and you did not try and fail.
  ([978f84c](https://github.com/dominicplouffe/yaaf/commit/978f84cf5))
- **The README now says what the website says: build a company, hire a CEO.**
  ([#74](https://github.com/dominicplouffe/yaaf/pull/74))
- **The docs now say what the app does: one provider is chosen for the install, and roles carry the
  effort.**
  The sentences from the class era are gone from the project and integration guides.
  ([729a721](https://github.com/dominicplouffe/yaaf/commit/729a7218c))

### Fixed

- **Every click on the inbox now does something.**
  Approve and Deny sat on requests where the click changed nothing.
  Sixteen capacity approvals were granted, and none of them moved a dial.
  One desk filed the same raise three times.
  If you approve a capacity request, yaaf now raises that dial through the amendment path.
  Every button names its effect.
  A heads-up must quote the standing order that asked for it.
  ([fa464d4](https://github.com/dominicplouffe/yaaf/commit/fa464d45d))
- **What you write in one place is now read in every place.**
  A note that you left on an Inbox decision was answered by a work run in a box that you never open.
  Then a new chat session told you that it still waited on you.
  One note got two answers.
  The boardroom lines of the CEO and its work runs are separate processes, and they share no memory.
  The boardroom is now the record that all of them read.
  A note on any decision is your line there.
  The chat lane no longer uses notices that the planning lane needs.
  Every lane sees what the CEO said last.
  A new session no longer reads platform lines as its own words.
  ([8964567](https://github.com/dominicplouffe/yaaf/commit/896456740))
- **Every route that your words arrive by is now one path.**
  You can also write on twenty-five other decisions.
  They include a cut or reworded requirement, an audit, a review, a commitment, an overrun, a paused
  project, a stood-down team and an extended hypothesis.
  Before this change, those words reached the CEO only as a notice that expired after one day.
  Now every one goes through the same record.
  The test suite fails on any route that does not.
  ([b867fb7](https://github.com/dominicplouffe/yaaf/commit/b867fb714))
- **The boardroom chat now sees what still waits, and not a day of work that is already done.**
  Before this change, it saw the last 24 hours of notices on every turn.
  That was ten thousand characters.
  Nine of them said "say it in the boardroom now" for flags that the CEO's own runs had already
  raised.
  ([40086cd](https://github.com/dominicplouffe/yaaf/commit/40086cdd8))
- **yaaf now writes the answer to a note on a decision, and the note never waits for one.**
  Before this change, yaaf took the answer from the room: the first line of the CEO after yours,
  whatever its subject was.
  When the chat session was off, a note on a decision did not wake anything, so it could wait until
  something else woke the CEO.
  ([#75](https://github.com/dominicplouffe/yaaf/pull/75))
- **The boardroom no longer warns about a refusal that the CEO already got past.**
  ([#58](https://github.com/dominicplouffe/yaaf/pull/58))
- **When you move between pages, you no longer land at the bottom of the page.**
  ([#56](https://github.com/dominicplouffe/yaaf/pull/56))
- **Every link that threw "s is not a function" after the scroll reset now works again.**
  ([#57](https://github.com/dominicplouffe/yaaf/pull/57))
- **Every text colour now meets 4.5:1 on the background that it really uses.**
  A contrast audit of every screen in both themes found approximately 950 text nodes that failed.
  The muted grey failed on the sidebar and on tab strips.
  Avatar initials used chart-slot colours, down to 2.24:1.
  Finished, paused and gone rows became pale with opacity until the text inside them failed.
  The audit also found text at 11px.
  The worst case now clears 4.94:1.
  ([#68](https://github.com/dominicplouffe/yaaf/pull/68))
- **The same colours now clear 4.5:1 on hovered backgrounds too.**
  That covers a hovered sidebar row, the selected shortcut in the command palette, and muted text on
  a hovered card.
  The worst case is now 4.73:1.
  ([#69](https://github.com/dominicplouffe/yaaf/pull/69))
- **Two focus states that showed nothing now show a ring.**
  One is the "in your own words" box in the founding interview.
  The other is an item in a split menu.
  ([#70](https://github.com/dominicplouffe/yaaf/pull/70))
- **The disabled Send button is no longer blank, and no text is smaller than 12px.**
  Twenty-four rules were below the minimum that the type scale promises.
  They include the "lead" tag of the team and the dependency labels of the roadmap.
  ([#71](https://github.com/dominicplouffe/yaaf/pull/71))
- **The undo toast is now readable.**
  Its text colour pointed at a token that does not exist.
  In the dark theme, the result was white text on near-white.
  ([#65](https://github.com/dominicplouffe/yaaf/pull/65))
- **Nothing in the stylesheet now reads a colour token that nothing declares.**
  The same mistake drew every warning in NewProject and Settings in grey.
  The stylesheet test now refuses it, with or without a fallback.
  ([#66](https://github.com/dominicplouffe/yaaf/pull/66))

## [0.3.0] - 2026-10-21

**You must do nothing.**
The unread count starts at zero and does not count your history.
The upgrade marks each existing member as having read the boardroom up to the moment of the upgrade.
The update script applies the database changes.

**The count.** This release has 7 changes. The script `scripts/count_changes.sh` in the repository derives that count.

### Added

- **The boardroom now has an unread count.**
  Each member gets a read mark.
  The badge counts the boardroom messages after that mark that anyone else wrote.
  It shows on the project card and on each desk row.
  The mark moves only when you look at the tab or when you speak, and it never moves back.
  Slack has no read receipts, so a read in Slack alone does not clear the mark.
  ([85c272b](https://github.com/dominicplouffe/yaaf/commit/85c272b1d))
- **A confirmed brief now holds a change of direction.**
  When you change direction, the CEO writes it back to you as a brief.
  The brief gives the goal in plain words as it now stands, and every standing order with its number.
  It also gives what no longer applies, with your words quoted.
  If you confirm the brief, it replaces the founding goal.
  It also puts the orders in the prompt of every agent on every run.
  The brief lists the retired orders too.
  So an agent that finds the old rule in a file or a memory knows that it is dead.
  The CEO is told to rewrite the files, scripts and memories that still say the old thing.
  The brief lands on Decisions, and you can edit it there.
  Settings → Brief edits the same three parts.
  This change also corrects a shared read mark that let the chat session take your messages every two
  seconds, so work runs never saw them.
  ([e26279f](https://github.com/dominicplouffe/yaaf/commit/e26279f38))

### Changed

- **The inbox is now quiet when it is empty, and the health card names the seats that never run.**
  An inbox at zero is one line, and not a banner.
  The health card and the Team page name a seat with no run in a week.
  The header badge says "problem" or "suggestion", and it opens Setup & health.
  Each person can put it away.
  ([#52](https://github.com/dominicplouffe/yaaf/pull/52))
- **The CEO now writes for a reader with no context.**
  Everything that a person reads must stand on its own.
  That includes boardroom messages, questions, approvals, flags and reviews.
  Each item must name things by what they are, and not by an ID or a platform word.
  Each number must come with what it is measured against.
  Times must be in your own timezone.
  A decision must give the situation, why it matters, the options, the recommendation, and what
  happens if you say nothing.
  ([#54](https://github.com/dominicplouffe/yaaf/pull/54))
- **A deliverable that the boardroom announces now opens the file itself.**
  The name links straight to the preview of that file, and does not tell you that it is on the
  Deliverables page.
  ([8219224](https://github.com/dominicplouffe/yaaf/commit/821922412))

### Fixed

- **A wait that ends by itself now raises no banner.**
  A scheduled start, pacing, the wake ceiling and batching are now quiet.
  The Overview shows a "resumes in …" line, and not a health finding.
  ([#53](https://github.com/dominicplouffe/yaaf/pull/53))
- **yaaf now announces a published deliverable in the boardroom, and not only in Slack.**
  Before this change, publishing wrote to the Slack channel and never to yaaf's own boardroom.
  So Slack knew something that the boardroom did not.
  ([a2abfbe](https://github.com/dominicplouffe/yaaf/commit/a2abfbe8a))

## [0.2.0] - 2026-10-14

**You must do three things when you upgrade.**

1. **Sign in with an account. The static admin token is gone.**
   Nothing reads `YAAF_ADMIN_TOKEN` now.
   Set `YAAF_ADMIN_EMAIL`, or pass `--admin-email`.
   The deploy or update script then makes that person the instance admin, and it prints a one-time
   link to set the password.
   Invite everyone else from Settings.
   yaaf refuses a script that sends the old token.
   Log in with `yaaf login`, or give the script a personal token in `YAAF_TOKEN`.
2. **Call the single-server scripts from `deploy/`.**
   They moved beside the compose file that they drive.
   `./update_single_server.sh` is now `deploy/update_single_server.sh`, and the deploy and kill
   scripts moved the same way.
   Change any cron entry or note that names the old path.
3. **Set `YAAF_PUBLIC_BASE_URL` if you serve yaaf over https.**
   It is now in `deploy/.env.example`, and not only in the deployment doc.
   It makes session cookies `Secure`, and MCP discovery advertises it.
   If you change it later, the MCP audience changes, so you must connect again the connectors that
   you already added.

The update script applies the database changes for you.

**The count.** This release has 11 changes. The script `scripts/count_changes.sh` in the repository derives that count.

### Changed

- **People sign in.**
  The dashboard and the CLI now authenticate a person, and not a client.
  They give accounts with passwords, browser sessions, personal tokens for scripts, and per-project
  roles with co-chairs who can decide.
  MCP connectors are the same, and MCP tokens work as they did.
  ([#47](https://github.com/dominicplouffe/yaaf/pull/47))
- **The single-server scripts are now in `deploy/`,** beside `_common.sh` and the compose file that
  they drive.
  Every doc and every hint on the screen names the new path.
  ([49c6e4d](https://github.com/dominicplouffe/yaaf/commit/49c6e4ddb))
- **`/app` now keeps the scheme of the browser behind a TLS proxy.**
  Behind a proxy that ends TLS, `/app` used to redirect to `http://host/app/`.
  That is the plain-http hop that a browser marks "Not Secure", and the redirect used the scheme that
  the server sees.
  `/app` now answers with a relative path.
  `deploy/.env.example` lists `YAAF_PUBLIC_BASE_URL`.
  Without that value, an install got cookies that were not `Secure`, and MCP discovery named
  `http://api:8080`.
  ([c9a2754](https://github.com/dominicplouffe/yaaf/commit/c9a2754ba))
- **Any harness and any provider now obey the same rules.**
  A seat can run on the Claude Agent SDK or the Claude CLI.
  It can also run on yaaf's own loop against the Messages API or any OpenAI-compatible server.
  A seat can run on the Codex CLI, the Gemini CLI or OpenCode too.
  yaaf meters every one of them against the one cap of the project.
  The boardroom runs on the CEO's own seat.
  ([#45](https://github.com/dominicplouffe/yaaf/pull/45))
- **The server now serves the Deliverables list.**
  The tab used to walk the whole workspace and send every file to the browser every 15 seconds for
  each tab.
  On a large project, the polls piled up and the tab stopped loading.
  A per-project index now answers search, filters, sort and day folders.
  The screen fetches only the rows that it shows.
  A stale reply can no longer overwrite a newer one.
  Responses are compressed, but file downloads are not.
  ([#46](https://github.com/dominicplouffe/yaaf/pull/46))
- **The project pages are rebuilt around three questions: what needs you, who does what, and whether
  the work is on track.**
  The pages give one Inbox, a live org chart, and an Overview that you can read in five seconds.
  ([#49](https://github.com/dominicplouffe/yaaf/pull/49))
- **A deliverable can now be 100 MB, and not 5 MB.**
  The old limit refused a ten-minute podcast mp3 at 9.5 MB.
  This is a trial.
  An upload is still one base64 request body, and downloads are still buffered.
  Because of that, a large file takes longer to publish, and it holds memory during the upload.
  ([435a210](https://github.com/dominicplouffe/yaaf/commit/435a21023))
- **A new model key now reaches the boardroom.**
  The chat session of the CEO used the credential that it started with for days.
  You replaced an exhausted key with a funded one, and the boardroom still answered "session limit"
  while every work run paid with the new key.
  The session now records which credential pays it, and it restarts when that credential changes.
  ([de196df](https://github.com/dominicplouffe/yaaf/commit/de196df9c))
- **The docs now say what the product is.**
  The history of the project starts on 14 August 2026.
  The docs give the monthly budget as a plan that needs an account when you cross it.
  The wall is above that plan, and the docs do not call the plan the wall.
  ([#48](https://github.com/dominicplouffe/yaaf/pull/48))

### Added

- **There is now an agent inbox, on the screen, in the CLI and over MCP.**
  What the agents ask you for has its own view.
  Your own chat bubble is readable, and it is not low contrast.
  The inbox banner says in plain words what it is about.
  ([#51](https://github.com/dominicplouffe/yaaf/pull/51))

### Fixed

- **yaaf now says when a model key does not cover the models of the team, and it offers the way out.**
  The founding flow used to accept a key for one provider when the roles named models on another
  provider.
  It failed only at the end.
  ([#50](https://github.com/dominicplouffe/yaaf/pull/50))

## [0.1.1] - 2026-10-07

**You must do nothing.**
This release changes no database schema and adds no settings.

**The count.** This release has 4 changes. The script `scripts/count_changes.sh` in the repository derives that count.

### Changed

- **Every seat moves to the 5.5 generation, and Opus costs approximately a fifth less.**
  All roles and defaults now name Opus 5.5 and Sonnet 5.5.
  Opus 5.5 lists at $4 and $20 per million tokens.
  Opus 5 lists at $5 and $25.
  Sonnet 5.5 has the same price as Sonnet 5.
  yaaf now moves a high-stakes seat on Opus 5 to 5.5, and does not keep it on the more expensive
  model.
  ([43b315c](https://github.com/dominicplouffe/yaaf/commit/43b315c7e))

### Fixed

- **A sign-in to an MCP connector now survives a change of address.**
  A registration binds a client to the callback that it named.
  yaaf used to register only when it had no client on file.
  The hostname of the install can change, for example to a new Tailscale name.
  After such a change, every sign-in was refused with `invalid_redirect`, and nothing on the yaaf side
  said why.
  yaaf now records the address that each client was registered for, and it registers again when that
  address moves.
  It never replaces a client that you pasted in by hand.
  ([1cd1747](https://github.com/dominicplouffe/yaaf/commit/1cd1747a1))
- **The settings rail now lines up, and the selected item is the bold one.**
  The items were centred under headings that were left aligned.
  Every idle item was heavier than the selected one, because a global button rule had more weight than
  the rule of the rail.
  ([56a4d55](https://github.com/dominicplouffe/yaaf/commit/56a4d5594))
- **The CEO can now put a team task on the board.**
  yaaf said that every field of the task tool was necessary.
  A team task must omit the parent, the assignee and the hypothesis.
  yaaf refused the call when they were omitted, and it refused the call again when they held empty
  values.
  One desk spent eight refusals on this over two runs, and left 26 accepted requirements with no task
  on the board.
  A field that a call can omit is now optional.
  This also unblocks data-source discovery and the removal of a stand-down condition.
  ([d6878e5](https://github.com/dominicplouffe/yaaf/commit/d6878e585))

## [0.1.0] - 2026-09-20

The version the repository was at when this changelog begins, tagged on the last commit before
1 October 2026 ([b588a33](https://github.com/dominicplouffe/yaaf/commit/b588a33)). Its release notes
are not in this file.

## Notes on method

**This project rewrote five earlier sections.** The 0.1.1, 0.2.0, 0.3.0, 0.4.0 and 0.5.0 sections
were rewritten in ASD-STE100 Simplified Technical English on 13 November 2026. The rewrite is commit
856e0ee at 2026-11-14T00:11Z, which is the evening of 13 November in Eastern time. No count,
version, tag, link or fact changed. The 0.6.0 section already had that form and did not change.

**The week.** Seven days, Thursday to Wednesday, counted from Thursday 1 October 2026: 1–7 October,
8–14 October, and so on. Each release is dated by the last day of its week. The cut is made in UTC,
because the public timestamps of a merge are UTC. Those timestamps are the merge time of the pull
request and the date that a GitHub Release carries. So anybody who checks the count against GitHub
gets the same week boundaries as this file.

**What counts as one change.** One pull request merged into the default branch during the week is one
change. One direct commit to the default branch that did not come through a pull request is one
change, and its SHA is the link in its entry. These count as zero: merge commits themselves (the pull
request they merge is counted once, for the pull request), reverts of something merged in the same
week, and changelog or version-bump commits made by this project.

**The version.** Six or more changes: the minor version goes up by one and the patch returns to zero
(0.2.4 becomes 0.3.0). Five or fewer, including exactly five: the patch goes up by one (0.1.0 becomes
0.1.1). A week with no changes gets no release and the version does not move.

**Where the numbers come from.** `scripts/count_changes.sh` in the repository derives every week's
count from `git log --first-parent` alone. It needs no token, no network and no API quota. It
classifies each entry as a pull request or a direct commit from the commit message of that entry. It
prints the version chain, with the counted PR numbers and commit SHAs under each week. Anybody can
re-run it against a clone and get the same numbers. The count was also checked against the list of
merged pull requests in GitHub. For each of the six weeks, the PR numbers in the script are the PR
numbers that GitHub records as merged into `main`, with one exception. The week that ended 11
November has one more merged pull request than the script lists. PR #121 published this project's
own changelog, so the rule counts it as zero. Every entry that the script reports as a direct commit
returns no associated pull request from GitHub.

**Two changes move a week depending on the time zone, and no version moves.** PR #52 was merged at
2026-10-15T01:02Z and PR #81 at 2026-10-29T00:04Z. Read in the chairman's Eastern time they land in
the previous week, which would make the weekly counts 4, 12, 6, 35, 22 and 21 instead of 4, 11, 7,
34, 23 and 21. Under either cut every week except the first is still six or more, so the version
chain is identical: 0.1.1, 0.2.0, 0.3.0, 0.4.0, 0.5.0, 0.6.0. The 1–7 October week has the same four
changes under both.

**One entry per change.** Every counted change appears exactly once above, under exactly one kind, so
a week's count can be checked by counting the entries in its section. Where one change would fit two
kinds it is filed by what an operator notices most. Where a change was replaced later in the same
week, both entries are kept and each describes what that change did when it landed, so the arithmetic
of the week stays visible. The token conversion of #81 was replaced by #82, and the seat editor had
three passes in #76, #77 and #80. The last of them states the behaviour you end up with.

**Database changes.** `pyproject.toml` and `yaaf/__init__.py` declare the version string, so an
installed package reports the same version as the release it came from. From 0.6.0 on, the commit
that carries a release's changelog section sets both files to that release's version. PR #124 is the
commit that added the 0.6.0 section, and it set both files to `0.6.0`. Every release from 0.2.0 on
adds database migrations. `deploy/update_single_server.sh` applies them on a server and `yaaf up`
applies them on a desktop install. An install driven by hand needs `alembic upgrade head`. No
migration in these six weeks deletes rows when it is applied. Seven of them rewrite rows that are
already there. This is what each one does to your rows. 0046 lower-cases the stored user emails,
because sign-in now matches on them exactly. It also gives every existing project's chairman the
membership row that creation writes today (0.2.0). 0048 stamps existing members as having read the
boardroom up to the upgrade, so the new badge does not count your history (0.3.0). 0054 fills in
`secrets.updated_at` from `created_at` where it was empty (0.4.0). 0055 renames the stored harness
names to `yaaf_loop`. It also pins the CLI that an OpenAI or Google API key used to drive, so no
seat changes engine on deploy (0.4.0). 0063 moves a cut obligation back to the cycle it was cut in
and re-says the old cycle scorecards (0.5.0). 0064 re-counts the "Met since last" figure frozen in
each meeting (0.5.0). 0071 expires the pending one-call grants that a denied tool can no longer let
through (0.6.0).

**The words.** Every entry is written in ASD-STE100 Simplified Technical English. The sentences are
short and each one carries one idea. The voice is active. There is no semicolon and no contraction.
An interface label quoted in backticks keeps its exact spelling, because it is a name and not prose.
`Couldn't` in the 0.4.0 section is a former label of that kind, and it stays.

[0.9.0]: https://github.com/dominicplouffe/yaaf/releases/tag/v0.9.0
[0.8.0]: https://github.com/dominicplouffe/yaaf/releases/tag/v0.8.0
[0.7.0]: https://github.com/dominicplouffe/yaaf/releases/tag/v0.7.0
[0.6.0]: https://github.com/dominicplouffe/yaaf/releases/tag/v0.6.0
[0.5.0]: https://github.com/dominicplouffe/yaaf/releases/tag/v0.5.0
[0.4.0]: https://github.com/dominicplouffe/yaaf/releases/tag/v0.4.0
[0.3.0]: https://github.com/dominicplouffe/yaaf/releases/tag/v0.3.0
[0.2.0]: https://github.com/dominicplouffe/yaaf/releases/tag/v0.2.0
[0.1.1]: https://github.com/dominicplouffe/yaaf/releases/tag/v0.1.1
[0.1.0]: https://github.com/dominicplouffe/yaaf/releases/tag/v0.1.0
