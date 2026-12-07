from django.conf import settings

from apps.notifications.emailing import send_email


def send_invitation_email(invitation):
    org = invitation.tenant.name
    send_email(
        invitation.email,
        f"You're invited to join {org} on HRMS Portal",
        heading=f"Join {org} on HRMS Portal",
        greeting="Hello,",
        paragraphs=[
            f"You have been invited to join {org} on HRMS Portal, where you can manage your leave, "
            "attendance, payslips and more.",
            "Click the button below to accept the invitation and set up your account.",
        ],
        details=[
            ("Organisation", org),
            ("Role", invitation.get_role_display()),
            ("Invitation expires", f"{invitation.expires_at:%d %b %Y}"),
        ],
        button=("Accept invitation", f"{settings.FRONTEND_URL}/accept-invite?token={invitation.token}"),
        footer="If you were not expecting this invitation, you can safely ignore this email.",
        org=org,
    )


def send_password_reset_email(user, token):
    send_email(
        user.email,
        "Reset your HRMS Portal password",
        heading="Reset your password",
        greeting=f"Hello {user.first_name or 'there'},",
        paragraphs=["We received a request to reset the password for your HRMS Portal account."],
        button=("Reset password", f"{settings.FRONTEND_URL}/reset-password?token={token}"),
        footer=(
            "If you did not request a password reset, you can ignore this email. "
            "Your password will stay the same."
        ),
    )
