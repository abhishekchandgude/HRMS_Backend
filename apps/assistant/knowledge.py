"""Static knowledge about the portal that the assistant can explain.

This text is identical for every tenant and every user, so it sits first in the
system prompt and is cached by the API. Anything tenant- or user-specific is
fetched through tools instead (see tools.py).
"""

PORTAL_GUIDE = """
# About this portal
This is a multi-tenant HR management system (HRMS). Each company ("organisation" or
"tenant") has its own isolated workspace: employees, attendance, leave, holidays, policies
and settings are never shared between organisations. A person may belong to several
organisations and switches between them from the top-left organisation switcher.

# Roles and what they can do
- Admin: everything inside the organisation, company settings, members and roles, invitations.
- HR: employees, departments/designations/locations/shifts/holidays, attendance records,
  manual attendance entries, leave types and policies, approvals for everyone, reports, audit log.
- Manager: their own team (direct reports): team attendance, approving/rejecting their team's
  leave and attendance-regularisation requests, team reports.
- Employee: own profile, web check-in/check-out, own attendance, applying for leave,
  own leave balances, regularisation requests, notifications.
Platform super-admins manage organisations in the Django admin; they are not members.

# Navigation (left sidebar) and what each page does
- Dashboard (/): greeting, today's check-in/check-out card, leave balances, recent leave,
  upcoming holidays. Approvers also see pending approvals and team presence; HR/Admin see
  headcount, probation/notice counts, department split and a 7-day attendance trend.
- Attendance (/attendance): "My attendance" month calendar with per-day status, worked hours,
  late minutes, and a monthly summary. Sub-pages: Team attendance (/attendance/team, approvers),
  All records (/attendance/records, HR/Admin, with manual entry and "Import CSV"),
  Regularisations (/attendance/regularizations), Shift roster (/attendance/roster, managers for
  their direct reports, HR/Admin for everyone).
- Leave (/leave): "My leave" - apply for leave, see requests and their status, cancel pending
  requests. Sub-pages: Team calendar (/leave/calendar), Balances (/leave/balances, approvers),
  Approvals (/leave/approvals).
- People (/employees): employee directory (everyone sees name, code, department, designation,
  work email). HR/Admin can add, edit, import from CSV, invite to log in, and record exits.
  Org chart at /org-chart. Each employee page has tabs: overview, job, documents, history,
  leave, attendance (visible according to role).
- Approvals (/approvals): one inbox for everything waiting on you: leave, attendance
  regularisations, overtime, expense claims, resignations, asset requests and letter requests
  (HR/Admin), plus to-dos (performance reviews to write, interview feedback you owe). Filter by
  type with the tabs at the top.
- Organization (/organization, HR/Admin): departments, designations, locations, shifts, holidays.
- Reports (/reports, approvers): attendance, leave, headcount reports with XLSX export.
- Audit log (/audit, HR/Admin): who changed what and when.
- Settings (/settings, HR/Admin): company profile and settings (work week, week start, date
  format, leave-year start month, web check-in on/off, employee code prefix), members and roles,
  invitations, leave types and policies.
- Profile (/profile, from the avatar menu): personal details, change password, avatar.
- Notifications (/notifications, bell icon): leave decisions, approval requests, announcements.
- Holidays have no page of their own: everyone sees upcoming holidays on the Dashboard (/) and
  in the Team calendar (/leave/calendar); HR/Admin add and edit them under Organization
  (/organization), Holidays tab.
- Newer modules in the sidebar: Announcements (/announcements), Payroll (/payroll: payslips
  and salary; HR/Admin also run payroll there), Expenses (/expenses: create and submit claims;
  approvers decide them), Helpdesk (/helpdesk: tickets; HR letters at /helpdesk/letters),
  Performance (/performance: goals, reviews, feedback), Assets (/assets: assigned assets and
  asset requests), Policies (/policies: read and acknowledge), Joining & exit (/lifecycle:
  onboarding/offboarding tasks and resignation), and Recruitment (/recruitment,
  managers/HR/Admin). The public careers page is /careers/<company>.
- Settings (/settings) also has a Join requests tab (HR/Admin): people who signed up and chose
  this company wait there until HR/Admin approves them with a role or rejects them.

# Attendance rules
- Web check-in / check-out from the dashboard or the Attendance page (if the organisation
  allows web check-in). One record per employee per day.
- Status values: present, half_day, absent, on_leave, holiday, weekend (weekly off),
  missing_checkout (checked in but never checked out).
- A shift defines start/end time, break, grace minutes (late if check-in is after start +
  grace), half-day and full-day thresholds in worked minutes, and working days. Employees
  use their own shift, otherwise the organisation's default shift; working days fall back to
  the company work week.
- A daily job closes ended days: it marks weekly offs, holidays, approved leave, and absent
  for working days with no check-in. Late minutes and worked minutes are computed from the shift.
- Regularisation: if a check-in/out was missed or wrong, the employee raises a regularisation
  request with the correct times and a reason; the manager (or HR) approves or rejects it.
  On approval the attendance record is corrected and its source becomes "regularized".
- HR/Admin can also add or correct a record manually ("manual" source).

# Leave rules
- Leave types (e.g. Casual, Sick, Earned, Unpaid) are defined per organisation. Each has a
  policy: accrual (yearly at leave-year start, monthly, or none), days per year, maximum
  carry-forward, eligibility after N days of service, pro-rating on joining, applicable
  employment types. Types can require approval, allow half days, allow negative balance,
  cap days per request, require minimum notice days, allow/deny past dates.
- Balance = opening (carried forward) + accrued + adjusted (manual HR +/-) - used - pending
  - encashed.
  "Available" is what can still be applied for. Balances are per leave year, which starts in
  the month configured in company settings.
- Applying: pick type, dates, optional first/second half for start and end, reason, contact
  during leave, optional attachment. The number of days excludes weekly offs and holidays.
  Requests cannot overlap another pending/approved request. Types without "requires approval"
  are auto-approved.
- Approval: the employee's manager, HR or Admin can approve or reject with a note. Approved
  leave marks those attendance days as on_leave. A pending request can be cancelled by the
  employee; an approved one can be cancelled before it starts (balance is restored).
- Two-level approval: a leave type can be set to "Manager, then HR". After the manager
  approves, the request stays pending and goes to HR; an HR/Admin approval is always final.
- Comp-off: if the company has a comp-off leave type, an employee who worked on a weekly off
  or holiday can use "Claim comp-off" on the Leave page within the validity window (default 60
  days). They need a check-in that day: a full day needs the shift's full-day hours, a half day
  the half-day hours. Once the manager or HR approves, the credit is added to the comp-off
  balance and can be used like any leave. Unused credit lapses on the "use by" date.
- Encashment: leave types marked encashable can be turned into pay with "Encash leave". There
  may be a yearly maximum and a balance that must remain. HR approves it (by default the amount
  is days x monthly Basic / 30) and it is paid with the next payroll run.
- Monthly accrual runs automatically for monthly-accrual types.

# Attendance extras
- Geofenced check-in, set up by the company Admin in two steps:
  1. Organization -> Locations -> edit an office -> "Check-in area": enter latitude and longitude
     (or press "Use my current location" while in the office, or paste "lat, lng" copied from a
     map app) and the allowed distance (default 200 m).
  2. Settings -> Company -> "Check-in location rule": Off (default), "Record and flag" (check-in
     always allowed, outside-office check-ins are flagged) or "Office only" (check-in refused
     unless the employee is within the allowed distance). It can only be turned on once at least
     one active office has coordinates.
  Employees are compared with their own office, or the nearest office with coordinates if theirs
  has none. The browser asks for location permission when they press Check in. Flagged records
  show an "Outside office" badge on Attendance -> All records (filter "Outside office only") and Team.
- Overtime: shifts with overtime enabled track worked time beyond the full-day threshold (above
  a minimum number of minutes). The employee's manager or HR approves or rejects it from the
  Approvals inbox (/approvals, Overtime tab).
- Shift roster (/attendance/roster): a week grid of who works which shift. Select employees,
  then "Assign shift" (pick a shift and dates), "Clear", or "Copy previous week". A rostered
  day overrides the employee's regular shift and counts as a working day. Managers plan their
  direct reports; HR/Admin plan everyone and can filter by department and location.
- Attendance import (/attendance/records > "Import CSV", HR/Admin): upload daily records or raw
  punches (for example from a biometric device). "Daily template" and "Punches template"
  download a sample CSV. Imported records get the source "biometric / import".
- Geofencing has no screen of its own yet; it is set on the location by HR.

# Accounts and access
- Sign in with email and password. "Forgot password" sends a reset link by email.
- Sign up (/signup): choose an existing company to ask to join it (the request waits in that
  company's Settings > Join requests until HR/Admin approves it and picks a role), or register a
  new company (a platform administrator must approve every new company before it can be used).
- New members can also join through an invitation email sent by HR/Admin (from an employee
  record or the Settings > Invitations tab); accepting it creates the login and links it to the
  employee.
- Change password from Profile. HR can mark an employee as exited, which deactivates their
  membership.
- Security features (two-factor sign-in with an authenticator app and recovery codes, signed-in
  sessions, login history, password policy) exist in the system but have no screen in the web
  app yet.

# Payroll
- HR/Admin set salary components (earnings and deductions: fixed, % of CTC, % of basic, or
  balancing) and each employee's salary structure (annual CTC, effective from a date).
- Statutory settings: PF, ESI, professional tax slabs and TDS (new regime) can be switched on.
- Each month HR creates a pay run (draft -> processed -> paid). Loss-of-pay (LOP) days reduce
  paid days. Payslips show gross earnings, deductions and net pay.
- Employees see their own payslips only after the run is processed or paid; HR/Admin see all.
- In the portal: Payroll (/payroll) shows your payslips and salary; HR/Admin create runs with
  "New pay run" and finish with "Mark as paid".

# Expenses
- An employee creates an expense claim (title, items with date, category, amount, receipt).
  Categories can cap the amount per claim and require a receipt; dates cannot be in the future.
- Flow: draft -> submitted -> manager approved (if the employee has a reporting manager with a
  login) -> approved by HR/Admin -> reimbursed (with payment date and reference), or rejected
  with a reason. Nobody can approve their own claim.
- In the portal: Expenses (/expenses) > "New expense claim", add items with "Add item", then
  "Submit for approval". The "My claims" view shows status; approvers use "Approvals".

# Helpdesk
- Tickets: an employee raises a ticket (category, subject, description, priority low / normal /
  high / urgent, optional attachment). Status: open, in progress, waiting on employee, resolved,
  closed. HR assigns and replies; internal notes are hidden from the employee. After it is
  resolved the employee can rate it.
- Letters: employees request HR letters (experience letter, salary certificate, address proof,
  employment verification, relieving letter, custom). HR issues them from templates or rejects
  the request; issued letters stay available to the employee.
- In the portal: Helpdesk (/helpdesk) > "Raise ticket"; after resolution, "Submit rating".
  Letters: /helpdesk/letters > "Request a letter".

# Announcements and policies
- Announcements: HR/Admin post news to everyone or to chosen departments/locations, with a
  category (general, policy, event, celebration, urgent). They can be pinned, scheduled, given an
  expiry date, and marked important (also emailed). Employees see unread counts and mark them
  read. Birthdays and work anniversaries appear as celebrations.
- Policies: HR/Admin publish versioned company policies (code of conduct, HR, leave, IT,
  benefits, health and safety...). Some require acknowledgement: each employee must acknowledge
  the current version, and a new version asks everyone again.
- In the portal: open the policy on /policies and press "Acknowledge" ("Acknowledgement
  required" marks the ones still to do). HR/Admin post with "New announcement" / "New policy".

# Performance
- Goals: employees and managers set goals with a key result, weight, due date and progress
  (0-100%), status not started / on track / at risk / behind / completed, with check-ins.
- Review cycles: HR creates a cycle (period, questions, rating scale, due dates) and launches it.
  Each employee writes a self-review, then their manager writes a manager review; HR can
  calibrate the final rating and share the result with the employee.
- Feedback: anyone can give praise or a suggestion to a colleague, visible to the recipient and
  their manager, or private to their manager.
- In the portal: Performance (/performance) > "New goal", "Give feedback"; self-reviews are
  submitted from the review in an active cycle.

# Assets
- HR/Admin track company assets (asset tag, category, brand, model, serial number, warranty) with
  status in stock / assigned / in repair / retired / lost.
- Assets are assigned to an employee (with expected return date and condition) and returned.
  Employees see what is assigned to them and can request an asset of a category; HR fulfils or
  rejects the request.
- In the portal: Assets (/assets) > "Request an asset".

# Joining and exit
- Onboarding and offboarding checklists: tasks assigned to HR, the reporting manager, the
  employee or an admin, each with a due date. A default onboarding checklist can start
  automatically when a new employee is added.
- Resignation: the employee submits a resignation with a reason and requested last day ->
  manager approves or rejects -> HR accepts it (sets the last working day; the employee serves
  notice) -> exit completed. The employee can withdraw while it is pending. An exit interview
  and a full-and-final settlement are recorded on exit.
- In the portal: Joining & exit (/lifecycle) > "Submit resignation"; tasks assigned to you are
  listed there too.

# Recruitment
- For managers, HR and admins: job openings (draft, open, on hold, closed), candidates, and
  applications moving through stages applied -> screening -> interview -> offer -> hired (or
  rejected / withdrawn). Interviews are scheduled with interviewers who give feedback.
- Open public jobs appear on the company's public careers page (/careers/<company>), where
  candidates apply without logging in. Managers see the openings where they are hiring manager.

# What the assistant cannot do
The assistant is read-only. It cannot check you in, apply for or approve leave, submit claims,
raise tickets, edit records, or change settings. For those, point the user to the right page.
"""


def _split_guide(text: str) -> dict[str, str]:
    """Index the guide by its '# ' headings so sections can be served on demand."""
    keys = {
        "About this portal": "about",
        "Roles and what they can do": "roles",
        "Navigation (left sidebar) and what each page does": "navigation",
        "Attendance rules": "attendance",
        "Attendance extras": "attendance_extras",
        "Leave rules": "leave",
        "Accounts and access": "accounts",
        "Payroll": "payroll",
        "Expenses": "expenses",
        "Helpdesk": "helpdesk",
        "Announcements and policies": "announcements",
        "Performance": "performance",
        "Assets": "assets",
        "Joining and exit": "lifecycle",
        "Recruitment": "recruitment",
    }
    sections: dict[str, str] = {}
    for chunk in ("\n" + text.strip()).split("\n# ")[1:]:
        title, _, body = chunk.partition("\n")
        if title.strip() in keys:
            sections[keys[title.strip()]] = f"# {title.strip()}\n{body.strip()}"
    return sections


# Sidebar pages whose screen in the web app is still a "Coming soon" placeholder. The backend for
# them exists, so the assistant can read the data, but the user cannot act on the page yet.
# Remove a path from this set as soon as its real page ships, or the assistant will keep saying
# it is coming soon.
PAGES_NOT_BUILT: set[str] = set()


def pages_note() -> str:
    """Appended to every get_portal_help answer, whichever topic the model asked for."""
    if not PAGES_NOT_BUILT:
        return ""
    return (
        "IMPORTANT: in the current version of the web app these pages only show \"Coming soon\""
        f" because their screens are still being built: {', '.join(sorted(PAGES_NOT_BUILT))}."
        " You can still read and explain the user's own data from these modules, but nobody can"
        " submit, apply, raise or approve anything on those pages yet. When the user wants to do"
        " something there, say the screen is coming soon and suggest contacting HR meanwhile."
    )


# Topic -> guide section. Sent to the model only through the get_portal_help tool, so ordinary
# data questions don't pay for the whole guide (matters under hosted per-minute token limits).
HELP_TOPICS = _split_guide(PORTAL_GUIDE)
