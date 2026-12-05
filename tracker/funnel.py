"""Rule-based TOFU / MOFU / BOFU classifier for AI Overview prompts.

Deterministic, no LLM. Rules are checked in order; the first match wins.
Every decision returns (stage, rule_id) so each label can be audited.
"""
import re

# ---------- lexicons ----------
# Things you enrol in / pay for (the product we sell)
EDU = r"(courses?|certifications?|certificates?|certified|programs?|programmes?|training|bootcamps?|diplomas?|classes|curriculum|syllabus|mba|pgp|pgdm|executive education|exec ed|learning paths?|online degree)"
# Institutions, platforms and competitors
PROVIDERS = (r"(iit|iim|metro tech|harbor|iisc|bits pilani|nit|isb|xlri|acmepro|acmehub|acme|upgrad|great learning|greatlearning|"
             r"simplilearn|coursera|edx|udemy|udacity|emeritus|talentsprint|intellipaat|edureka|analytics vidhya|"
             r"jigsaw|imarticus|fde ?\.? ?hub|fde\.academy|deeplearning\.ai|nptel|swayam|google cloud skills|"
             r"aws training|microsoft learn|ibm skillsbuild|harvard|stanford|mit|wharton|kellogg|cornell)")
# Money / enrolment / proof-of-quality words
BUY = (r"(fees?|cost|costs|price|pricing|emi|scholarships?|admissions?|admission process|eligibility|enrol|enroll|"
       r"apply|application|batch|duration|placements?|placement record|refund|discount|reviews?|ratings?|"
       r"alumni|accredited|accreditation|recognised|recognized|ranking|ranked)")
# Choosing between options
SELECT = (r"(best|top|which|recommend|recommended|suggest|help me (choose|evaluate|pick|find|compare)|"
          r"tell me the best|should i (choose|join|take|do|pick)|vs|versus|compared|comparison|alternatives?|"
          r"worth it|good|right for me|for working professionals|for freshers|for beginners|for students|"
          r"for managers|for engineers|with placement|online|in india|near me|part[- ]time|weekend|live)")
# Jobs, roles and career-path words
CAREER = (r"(salary|salaries|pay|package|ctc|lpa|stipend|jobs?|hiring|openings|vacanc(y|ies)|recruit(er|ers|ment)|"
          r"companies|employers|career|careers|scope|future of|demand for|job description|jd|"
          r"roles? and responsibilities|responsibilities|day in the life|skills( required)?|qualifications?|"
          r"how to become|become an?|roadmap|learning path|transition|switch to|switch from|switch careers?|move into|"
          r"what does an? [a-z ]+ do|day to day|"
          r"interview questions|interview prep|interview process|resume|cv|portfolio|"
          r"good career|freshers?|experienced|promotion|degree to become|do you need a degree)")
ROLE = (r"(engineer|engineers|engineering|developer|developers|manager|managers|management|marketer|marketers|"
        r"marketing|analyst|analysts|scientist|scientists|consultant|consultants|researcher|researchers|"
        r"devops|mba|logistics|supply chain|procurement|product manager|pm|fde|operations|role|profession)")
# Learning / definitional markers
LEARN = (r"(what is|what are|what does|meaning|means|definition|define|explained|explain|how does|how do|"
         r"how to (use|build|implement|calculate|write|create|install)|tutorial|guide|example|examples|"
         r"diagram|formula|types of|difference between|introduction to|basics|for dummies|cheat ?sheet|"
         r"format|template|algorithm|circuit|gate|theorem|architecture|mechanism)")
TOOLS = (r"(tools?|frameworks?|libraries|library|platforms?|apps?|simulators?|sdks?|apis?|models?|"
         r"books?|resources|papers|datasets?|plugins?|extensions?)")
TECH = (r"(qubit|bit|lora|sft|rag|fine[- ]tuning|llm|slm|langchain|langgraph|crewai|autogen|qiskit|cirq|"
        r"pennylane|q#|transformer|attention|classical computing|quantum computing|machine learning|"
        r"generative ai|agentic ai|takt time|cycle time|kanban|six sigma)")

def has(p, s): return re.search(r"\b" + p + r"\b", s) is not None

def vs_sides(s):
    m = re.split(r"\b(?:vs\.?|versus)\b", s)
    return [x.strip() for x in m] if len(m) > 1 else None

RULES = []
def rule(rid, stage):
    def deco(fn):
        RULES.append((rid, stage, fn)); return fn
    return deco

# ---------- BOFU: choosing / paying for a programme ----------
@rule("B1 provider vs provider", "BOFU")
def _(s):
    sides = vs_sides(s)
    return bool(sides) and sum(has(PROVIDERS, x) for x in sides) >= 1 and not has(TECH, s)

@rule("B2 programmes compared", "BOFU")
def _(s): return has(EDU, s) and has(r"(compared|comparison|vs|versus|alternatives?)", s)

@rule("B3 provider + edu/buy word", "BOFU")
def _(s): return has(PROVIDERS, s) and (has(EDU, s) or has(BUY, s) or has(r"(review|reviews|worth it)", s))

@rule("B4 provider + topic (e.g. 'iim kozhikode ai product management')", "BOFU")
def _(s): return has(r"(iit|iim|metro tech|harbor|iisc|isb|xlri|bits pilani)", s) and not has(CAREER, s)

@rule("B5 fees/cost/price of a programme", "BOFU")
def _(s): return has(BUY, s) and (has(EDU, s) or has(PROVIDERS, s))

@rule("B6 edu noun + selection modifier", "BOFU")
def _(s): return has(EDU, s) and has(SELECT, s) and not has(r"(how to become|roadmap|salary|jobs?)", s)

@rule("B7 'is X course/cert/mba worth it'", "BOFU")
def _(s): return has(r"worth it", s) and has(EDU, s)

@rule("B8 bare edu noun on a programme topic", "BOFU")
def _(s): return has(EDU, s) and not has(LEARN, s) and not has(CAREER, s) and not has(TOOLS, s)

@rule("B9 short head term 'best/top <programme topic>'", "BOFU")
def _(s): return bool(re.match(r"^(best|top) ", s)) and len(s.split()) <= 3 and not has(TOOLS, s) and not has(LEARN, s)

# ---------- MOFU: weighing a career path ----------
@rule("M1 career/job/salary word", "MOFU")
def _(s): return has(CAREER, s)

@rule("M2 role-or-field vs role-or-field", "MOFU")
def _(s):
    sides = vs_sides(s)
    return bool(sides) and all(has(ROLE, x) for x in sides) and not all(has(TECH, x) and not has(ROLE, x) for x in sides)

@rule("M3 'is X worth it / a good career' (not a course)", "MOFU")
def _(s): return has(r"(worth it|good career|worth learning|in demand)", s)

@rule("M4 companies / employers", "MOFU")
def _(s): return has(r"(companies|employers|startups) (hiring|in|that)", s) or has(r"top .* companies", s)

@rule("M5 how AI changes a role", "MOFU")
def _(s): return has(r"(changing|redefining|replace|replacing|impact of ai on)", s) and has(ROLE, s)

# ---------- TOFU: learning a topic ----------
@rule("T1 definition / how-to / concept marker", "TOFU")
def _(s): return has(LEARN, s)

@rule("T2 tools, frameworks, books, platforms", "TOFU")
def _(s): return has(TOOLS, s)

@rule("T3 tech-concept comparison", "TOFU")
def _(s): return bool(vs_sides(s))

# ---------- weak fallbacks ----------
@rule("M6 company + role (e.g. 'palantir fde')", "MOFU")
def _(s): return has(r"(fde|forward deployed engineers?|product managers?|operations managers?|performance marketers?|quantum (software )?engineers?)", s)

@rule("T9 default: topic query", "TOFU")
def _(s): return True

def classify(prompt):
    s = re.sub(r"\s+", " ", prompt.lower().strip())
    for rid, stage, fn in RULES:
        if fn(s):
            return stage, rid
    return "TOFU", "T9 default: topic query"
