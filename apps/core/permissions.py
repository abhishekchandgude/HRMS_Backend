from rest_framework.permissions import SAFE_METHODS, BasePermission


class Role:
    ADMIN = "admin"
    HR = "hr"
    MANAGER = "manager"
    EMPLOYEE = "employee"

    CHOICES = [
        (ADMIN, "Tenant Admin"),
        (HR, "HR"),
        (MANAGER, "Manager"),
        (EMPLOYEE, "Employee"),
    ]
    ALL = (ADMIN, HR, MANAGER, EMPLOYEE)
    STAFF = (ADMIN, HR)  # can manage org-wide data
    APPROVERS = (ADMIN, HR, MANAGER)


def membership_role(request):
    membership = getattr(request, "membership", None)
    return membership.role if membership else None


class IsTenantMember(BasePermission):
    """Authenticated and resolved to an active tenant membership."""

    message = "You are not a member of this organisation."

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and getattr(request, "tenant", None))


class HasRole(BasePermission):
    """Factory: `HasRole(Role.ADMIN, Role.HR)` -> permission class."""

    roles: tuple = ()
    message = "Your role does not allow this action."

    def __new__(cls, *roles):
        if roles:
            return type("HasRole", (HasRole,), {"roles": roles})
        return super().__new__(cls)

    def has_permission(self, request, view):
        if not IsTenantMember().has_permission(request, view):
            return False
        return membership_role(request) in self.roles


class ReadAnyWriteStaff(BasePermission):
    """Any member may read; only Admin/HR may write."""

    message = "Only HR or admins can modify this resource."

    def has_permission(self, request, view):
        if not IsTenantMember().has_permission(request, view):
            return False
        if request.method in SAFE_METHODS:
            return True
        return membership_role(request) in Role.STAFF


class ReadAnyWriteAdmin(BasePermission):
    """Any member may read; only the company Admin may write (company setup data)."""

    message = "Only the company admin can modify this resource."

    def has_permission(self, request, view):
        if not IsTenantMember().has_permission(request, view):
            return False
        if request.method in SAFE_METHODS:
            return True
        return membership_role(request) == Role.ADMIN


class IsPlatformAdmin(BasePermission):
    message = "Platform administrator access required."

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and request.user.is_superuser)
