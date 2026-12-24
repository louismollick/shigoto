# shigoto

Finds lab and food QA jobs for one candidate and ranks them by how worth applying they are.

## Language

### Postings

**Job**:
One real opening, possibly seen on several sources and merged into a single row.
_Avoid_: Posting, listing, row

**Requisition**:
The employer's own ID for an opening, read from its posting URL. Postings with the same requisition, title and Target Metro are one Job.
_Avoid_: Req, posting ID

**Excluded**:
A job hidden because it no longer passes the city or title filters; kept for its reviews.
_Avoid_: Filtered, deleted

**Closed**:
A job whose employer or available listings indicate applications have ended. With no employer link, a healthy Indeed omission can be discounted after 30 days unseen if an independent board confirms removal and every other checkable posting agrees.
_Avoid_: Expired, removed

**Employer Page**:
The employer's own posting, on its listing or behind an aggregator's apply URL. It decides whether a job is open and is the link shown.
_Avoid_: Direct link, ATS link

**Skip**:
The reviewer's call not to pursue a job, including when its posting is dead but the app can't tell. Skipped jobs get no AI review or closure checks.
_Avoid_: Manually closed, hidden

### Candidate

**Candidate Profile**:
What the reviewer is told about the candidate: skills, methods, experience, languages and constraints from her CV.
_Avoid_: Resume, bio

**Target Metro**:
Calgary, Toronto, Vancouver or Ottawa, including anywhere within about one hour's drive of the city centre. Closer is better.
_Avoid_: Target city, location

**Pay Floor**:
$55,000 CAD a year of base pay. A confirmed maximum below it is rejected. Rank at the low end of stated hours and check eligibility at the high end. Without stated hours use 37.5 and 40 hours per week respectively, with a 5% margin below the floor for Maybe. An offer that needs extra hours or more than the midpoint of a bounded pay range to clear the floor stays Maybe at best.
_Avoid_: Pay preference, pay target

**Negotiable**:
Pay the employer explicitly leaves open. Open offers within 5% below the Pay Floor can be Maybe pending confirmation.
_Avoid_: Flexible, DOE

### Review

**Hard Blocker**:
A stated requirement or condition that makes a job not worth applying to, regardless of fit.
_Avoid_: Dealbreaker, disqualifier

**Decision**:
Recommend, Maybe or Reject, derived from the final score.
_Avoid_: Verdict, status

**Off-hours Shift**:
A fixed schedule that is overnight or starts before 6am. Always a hard blocker; rotating schedules are not off-hours.
_Avoid_: Night shift, graveyard

**Casual Role**:
Casual, on-call or part-time work. Always a hard blocker.
_Avoid_: Temp
