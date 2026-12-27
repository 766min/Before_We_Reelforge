# Before We Reelforge

**English** · [한국어](README.ko.md)

**Before We Reelforge turns developers’ learning notes into short Instagram Reels for people stuck on the same problem.** Each video starts with one question and walks a beginner through the answer.

We’re piloting this with our own team’s *Today I Learned* (TIL) notes. We use AI to draft and compare explanations. We schedule a Reel on Instagram only after a team member or the team lead reviews the finished video and approves it for publication.

## Why we built it

A note that jogs your memory can leave a newcomer guessing. You might write “added a retry key” and remember the whole afternoon you spent tracking down duplicate orders. A reader still needs to know how a single click could place two orders.

Recreating that context takes time. Asking AI to fill in the gaps risks turning a hunch into a confident explanation. Our goal is to make it easier to share what we learned while keeping every claim grounded in the team’s records.

## From a debugging note to a Reel

Here’s a fictional example of what a viewer might hear.

**The team’s notes**

> One click, two orders. The server saved the first order, but the response timed out. The app retried. We fixed it by reusing the same key for both attempts and returning the original order on retry.

**A possible voiceover**

> “You tapped ‘Order’ once. Why did two orders show up?
>
> The shop got your order, but your phone didn’t get the confirmation in time. So it asked again, and the shop treated that as a second order.
>
> Now your phone sends the same reference number when it tries again. The shop recognizes it and sends back the first order’s confirmation.”

## Who selects the storyboard and who approves the video?

1. **Check the facts.** We bring together notes about the same question and check what the evidence supports. If the accounts disagree, production pauses while the team lead (administrator) investigates.
2. **Compare explanations.** AI drafts storyboards that explain the same facts in different ways. One might start with the shopper’s surprise, another with the server’s timeline. We compare how accurately and clearly each explains the problem to a beginner. We’re still developing the third teaching style.
3. **Select a storyboard.** By default, we automatically select the highest-scoring storyboard that passes evaluation. It goes straight to pre-production checks without separate approval. When a manual choice is needed, such as a tie for first place, **only the team lead** can choose which storyboard to produce.
4. **Review the finished video.** The selected storyboard becomes a video with narration, captions and visuals. **Both team members and the team lead** can approve publication and set the posting time. **Only the team lead** can reject the video by requesting a remake, asking for storyboard changes or discarding it.

## Explore the project

Most project documents are in Korean.

[Project goals](docs/problem.md) · [Task guide](docs.md) · [Architecture](docs/architecture/README.md) · [Evaluation criteria](evals/README.md) · [Contributing](CONTRIBUTING.md)

<a name="independent-persona-evaluation"></a>
<a name="reviewing-a-revision-after-independent-evaluation"></a>

[Evaluation examples](docs/evaluation-examples.md)
