# Estimates and their limits

When a paper has reviews and no outcome yet, its page shows a chance of acceptance. This page says where the number
comes from. It is a model, not a forecast for your paper: use it to see roughly where the scores lie, never to decide
whether to write the rebuttal.

You can switch it off in Settings under "Chance of acceptance".

## Three kinds

| Shown for | What it is |
|---|---|
| ACL Rolling Review papers | A model fitted to public statistics, described below. |
| Other venues with a known acceptance rate | Only the venue's latest acceptance rate. There is no model for their scores, so they are not used. |
| Anything else | Nothing. |

The page always names which kind it shows and what it is based on.

## The model for ARR papers

The ACL conferences (ACL, EMNLP, NAACL, EACL and others) do not publish how many papers with a given score were
accepted. Two other things are public:

- for each ARR cycle, how many papers had each mean reviewer score and how many had each meta-review score
  ([stats.aclrollingreview.org](https://stats.aclrollingreview.org)),
- for each venue, how many ARR submissions became main conference papers and how many became Findings papers (the front
  matter of the proceedings in the [ACL Anthology](https://aclanthology.org)).

For every venue edition for which both exist, `scripts/calibrate.py` does this:

1. It treats the area chair's judgment of a paper as the mean reviewer score plus noise, and fits the noise so that the
   first histogram, blurred by it, looks like the second one.
2. It assumes that papers are accepted in order of that judgment. The published number of accepted papers then gives two
   cut-offs: one for the main conference and one for Findings.
3. The chance of a paper is the chance that its mean score plus noise lies above the cut-off. When you have entered the
   meta-review score, that score is used instead, and the only doubt left is that it is rounded to half points. When it
   lies clear of the cut-offs, the page only says on which side it is and shows no percentages.

For a venue that takes ARR papers for the main conference only, such as COLING 2027, the first cut-off alone counts and
no chance is shown for Findings.

The page shows the median over these editions and the range between the lowest and the highest one. The numbers and
their sources are in [`paperdesk/data/calibration.yaml`](../paperdesk/data/calibration.yaml).

## What is wrong with it

- Step 2 is an assumption. Area chairs and programme chairs also weigh the text of the reviews, the rebuttal, the topic
  and the balance of the programme. Nobody can check the model against real decisions, because it is not published which
  scores were accepted.
- The noise is only what the two histograms show. Real decisions vary more, so chances near 0% or 100% are too sure of
  themselves. To soften this, the widest noise found in any cycle is used for all of them, and the page says "<5%" or
  ">95%" instead of an exact number at the ends.
- It knows nothing about your paper but the scores: not the confidence of the reviewers, not whether a reviewer has
  already promised to raise a score, not a missing limitations section.
- Cut-offs move from year to year. An estimate for next year's edition is based on earlier ones.

## Your own numbers

A file `calibration.yaml` in the data folder replaces the shipped one. The shortest version uses a plain curve instead
of the fitted model, with a 50% chance at `mid` and a steeper rise for a smaller `width`:

```yaml
arr:
  main: {mid: 3.6, width: 0.28}
  any: {mid: 2.9, width: 0.28}
```

`main` is the main conference, `any` is the main conference or Findings. A value that cannot be used is passed over, and
a banner names it.

To repeat the fit with newer statistics, collect them in the format that the head of `scripts/calibrate.py` describes
and run the script. The full input is not in the repository, because ARR publishes its histograms without a licence.
`calibration.yaml` only holds the seven score counts of the newest cycle as ARR published them, to say how many papers
had a higher score.

## Suggested venues

"Where to send it" (after a submission "Where it can go next") on the page of a paper lists the open deadlines of the
venues you watch; while the paper is under review, only those after its decision, if that date is known. Venues that
share an area with the paper come first, then the higher ranked ones
([CORE](https://portal.core.edu.au/conf-ranks/) A* or CCF A, then CORE A or CCF B), then the nearer deadline. It does
not read your paper.
