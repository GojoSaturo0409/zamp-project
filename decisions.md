# Decisions

Numbers are in `TEST_RESULTS.md`.

## 1. The LLM only reads documents; plain code makes every matching decision
Why: one wrong match costs four to ten times what a correct one earns, so every decision had to be testable and reproducible. The model's only job is turning scans (and emails my regexes can't parse) into text. That text goes through the same parser as ordinary emails, so the model never picks an invoice or does arithmetic. It's cheap too: dev took 12 calls for $0.0019, and a hidden-size synthetic run took about 180 calls for $0.03.
Rejected: letting the LLM do the matching. I couldn't audit it, and its mistakes would be expensive. A multi-agent setup would have added cost and hidden the logic.

## 2. The price sheet decides match, review or skip, not a fixed threshold
Why: hidden data is scored under three price sheets, and a cut-off tuned for one is wrong for the others. For each group I compare `p·C − (1−p)·W` (match), `p·B − R` (review) and 0 (skip), and take the largest. At default prices that means matching above about 0.86. When a wrong match costs ₹5,000 the cut-off rises to about 0.95, and on the harshest sheet reviewing stops paying, so the engine stops sending groups for review.
Rejected: a hand-picked confidence threshold, and lowering it to get more recall.

## 3. One probability for the whole group, counting its rivals, and no fitted calibrator
Why: a perfect 1:1 fit means little if the same customer has an identical invoice next to it. So the scorer turns the evidence into a probability and then shares it among the groups competing for the same line or invoice. I tried Platt, isotonic, logistic regression and evidence tiers, validated with customer-grouped folds. Isotonic and logistic looked best on the data they were fitted to, but on independently generated worlds they were worse calibrated than the raw scores (calibration error 0.014 and 0.032, against 0.009 for raw). So I kept the raw scorer, and I treat dev results as contaminated, because I had read the answer key.
Rejected: shipping whichever calibrator scored best on its own training data.

## 4. Unusual payments are matched only when an email explains them and the sums add up
Why: the brief says customers usually explain anything odd. So each email becomes a structured claim (paid or promised, invoice references, amount, UTR, deductions). A short payment, a split or a multi-invoice payment is accepted only when the amount paid plus the stated deductions equals the invoice total, give or take the bank fee. One rule covers TDS, discounts, credit notes and documented groups of two to six transfers. A promise never creates a match on its own, and an email about a payment that bounced can't vouch for some other credit.
Rejected: wider tolerances and brute-force many-to-many search. Both would raise recall but invite plausible-looking wrong matches.

## 5. Test on data I didn't tune on, and say plainly what it doesn't prove
Why: dev has only 105 groups and I'd seen the answers. I wrote generators for hidden-size data and for small worlds stacking five or more traps. Before each holdout run I froze the code by hash (`FREEZE.json`, `FREEZE2.json`) and changed nothing in response. The second run had no precision violations across 300 adversarial worlds, and 4 wrong matches out of about 2,380 at full scale. The catch is that I wrote the generators, so this isn't independent real-world data and doesn't prove real-world accuracy.
Rejected: tuning until dev was perfect; calling generated data a real holdout.
