from django.conf import settings
from django.db import models

from apps.core.files import private_storage
from apps.core.models import TenantModel


def document_path(instance, filename):
    return f"tenants/{instance.tenant_id}/employees/{instance.employee_id}/{filename}"


def avatar_path(instance, filename):
    return f"tenants/{instance.tenant_id}/avatars/{instance.id}/{filename}"


class Employee(TenantModel):
    class Status(models.TextChoices):
        PROBATION = "probation", "Probation"
        ACTIVE = "active", "Active"
        NOTICE = "notice", "On notice"
        EXITED = "exited", "Exited"

    class EmploymentType(models.TextChoices):
        FULL_TIME = "full_time", "Full time"
        PART_TIME = "part_time", "Part time"
        CONTRACT = "contract", "Contract"
        INTERN = "intern", "Intern"

    class Gender(models.TextChoices):
        MALE = "male", "Male"
        FEMALE = "female", "Female"
        OTHER = "other", "Other"
        UNSPECIFIED = "", "Prefer not to say"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="employee_profiles",
    )
    employee_code = models.CharField(max_length=20)
    first_name = models.CharField(max_length=60)
    last_name = models.CharField(max_length=60, blank=True)
    work_email = models.EmailField(blank=True)
    personal_email = models.EmailField(blank=True)
    phone = models.CharField(max_length=32, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    gender = models.CharField(max_length=10, choices=Gender.choices, blank=True, default="")
    marital_status = models.CharField(max_length=20, blank=True)
    blood_group = models.CharField(max_length=5, blank=True)
    nationality = models.CharField(max_length=60, blank=True)
    avatar = models.ImageField(upload_to=avatar_path, max_length=255, blank=True, null=True)

    department = models.ForeignKey(
        "organization.Department", null=True, blank=True, on_delete=models.SET_NULL, related_name="employees"
    )
    designation = models.ForeignKey(
        "organization.Designation", null=True, blank=True, on_delete=models.SET_NULL, related_name="employees"
    )
    location = models.ForeignKey(
        "organization.Location", null=True, blank=True, on_delete=models.SET_NULL, related_name="employees"
    )
    shift = models.ForeignKey(
        "organization.Shift", null=True, blank=True, on_delete=models.SET_NULL, related_name="employees"
    )
    manager = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="reports"
    )

    employment_type = models.CharField(
        max_length=16, choices=EmploymentType.choices, default=EmploymentType.FULL_TIME
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    date_joined = models.DateField(null=True, blank=True)
    probation_end_date = models.DateField(null=True, blank=True)
    date_exited = models.DateField(null=True, blank=True)
    exit_reason = models.TextField(blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("first_name", "last_name")
        constraints = [models.UniqueConstraint(fields=("tenant", "employee_code"), name="uniq_employee_code")]
        indexes = [
            models.Index(fields=("tenant", "status")),
            models.Index(fields=("tenant", "department")),
            models.Index(fields=("tenant", "manager")),
            models.Index(fields=("tenant", "work_email")),
        ]

    def __str__(self):
        return f"{self.employee_code} {self.full_name}"

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def is_working(self):
        return self.status != self.Status.EXITED

    def is_managed_by(self, employee) -> bool:
        """True if `employee` is anywhere up the reporting chain (max depth 10)."""
        current, depth = self.manager, 0
        while current is not None and depth < 10:
            if current.pk == employee.pk:
                return True
            current, depth = current.manager, depth + 1
        return False

    def team_ids(self) -> set:
        """Ids of everyone below this employee in the reporting chain (max depth 10)."""
        ids: set = set()
        frontier = {self.pk}
        for _ in range(10):
            nxt = set(Employee.objects.filter(manager_id__in=frontier).values_list("id", flat=True))
            nxt -= ids | {self.pk}
            if not nxt:
                break
            ids |= nxt
            frontier = nxt
        return ids


class Address(TenantModel):
    class Kind(models.TextChoices):
        CURRENT = "current", "Current"
        PERMANENT = "permanent", "Permanent"

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="addresses")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.CURRENT)
    line1 = models.CharField(max_length=160)
    line2 = models.CharField(max_length=160, blank=True)
    city = models.CharField(max_length=80)
    state = models.CharField(max_length=80, blank=True)
    postal_code = models.CharField(max_length=16, blank=True)
    country = models.CharField(max_length=2, default="IN")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("tenant", "employee", "kind"), name="uniq_address_kind")
        ]


class EmergencyContact(TenantModel):
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="emergency_contacts")
    name = models.CharField(max_length=120)
    relationship = models.CharField(max_length=60)
    phone = models.CharField(max_length=32)
    email = models.EmailField(blank=True)
    is_primary = models.BooleanField(default=False)


class BankDetail(TenantModel):
    employee = models.OneToOneField(Employee, on_delete=models.CASCADE, related_name="bank_detail")
    account_holder = models.CharField(max_length=120)
    bank_name = models.CharField(max_length=120)
    account_number = models.CharField(max_length=40)
    ifsc_or_swift = models.CharField(max_length=20, blank=True)
    branch = models.CharField(max_length=120, blank=True)
    tax_id = models.CharField(max_length=40, blank=True, help_text="PAN / SSN / national tax id")


class Document(TenantModel):
    class Kind(models.TextChoices):
        ID_PROOF = "id_proof", "ID proof"
        ADDRESS_PROOF = "address_proof", "Address proof"
        EDUCATION = "education", "Education"
        EXPERIENCE = "experience", "Experience letter"
        CONTRACT = "contract", "Contract / offer"
        OTHER = "other", "Other"

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="documents")
    title = models.CharField(max_length=160)
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.OTHER)
    file = models.FileField(upload_to=document_path, max_length=255, storage=private_storage)
    expires_at = models.DateField(null=True, blank=True)
    is_verified = models.BooleanField(default=False)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("-created_at",)


class EmploymentHistory(TenantModel):
    """Snapshot each time department/designation/manager/status changes."""

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="history")
    effective_date = models.DateField()
    department = models.ForeignKey(
        "organization.Department", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    designation = models.ForeignKey(
        "organization.Designation", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    manager = models.ForeignKey(Employee, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    status = models.CharField(max_length=16, blank=True)
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ("-effective_date", "-created_at")
