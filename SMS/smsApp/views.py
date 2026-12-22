import csv
import io
import datetime
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urlencode

from django.contrib.auth import logout as auth_logout, update_session_auth_hash
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import LoginView as DjangoLoginView
from django.core.exceptions import ValidationError
from django.contrib.auth.password_validation import validate_password
from django.contrib import messages
from django.http import Http404, HttpResponse, HttpResponseForbidden, JsonResponse, FileResponse
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.text import slugify
from django.views import View
from django.views.generic import RedirectView, TemplateView
from botocore.exceptions import ClientError

from .validators import (
    COURSE_MATERIAL_TYPE_TO_CATEGORY,
    FileValidationError,
    validate_course_material_content,
    validate_document_content,
    validate_course_material_content,
    validate_document_content,
    validate_image_content,
    validate_pdf_content,
    validate_upload,
)
from .models import (
    AcademicYear,
    Announcement,
    Assessment,
    AssessmentComponent,
    AssessmentStructure,
    AssessmentType,
    AssessmentMark,
    ASSIGNABLE_USER_ROLE_VALUES,
    Assignment,
    AssignmentResource,
    AssignmentSubmission,
    AttendanceRecord,
    AuditLog,
    AttendanceSession,
    Campus,
    Class,
    ClassSubject,
    CourseMaterial,
    Curriculum,
    Department,
    Discussion,
    Enrollment,
    FeeCategory,
    FeeConcession,
    FeeStructure,
    FeeStructureItem,
    FeeStructureTransport,
    GradeBand,
    GradingScheme,
    Guardian,
    Invoice,
    LeaveRequest,
    Notification,
    Payment,
    PaymentAllocation,
    Period,
    Program,
    Quiz,
    QuizAnswer,
    QuizAttempt,
    QuizOption,
    QuizQuestion,
    Refund,
    ReportCard,
    ReportTemplate,
    Staff,
    StaffAttendanceRecord,
    StaffQualification,
    Stream,
    Student,
    StudentGuardian,
    Room,
    Subject,
    School,
    TeachingAssignment,
    Term,
    TimetableSlot,
    Transcript,
    User,
)
from .permissions import RoleRequiredMixin
from .middleware import user_can_access_school
# Only the eight roles in the active school hierarchy can be assigned.
ACTIVE_ROLE_VALUES = ASSIGNABLE_USER_ROLE_VALUES
ACTIVE_ROLE_CHOICES = tuple((value, label) for value, label in User.Role.choices if value in ACTIVE_ROLE_VALUES)

from .services import (
    attach_teacher_to_scheduled_lessons,
    apply_financial_adjustment,
    change_student_status,
    compute_school_academic_summary,
    compute_school_attendance_summary,
    compute_school_financial_summary,
    compute_student_subject_completion,
    compute_staff_workload,
    compute_student_account_summary,
    compute_family_account_summary,
    compute_weighted_average,
    ensure_current_term_invoice_for_student,
    _school_logo_data_uri,
    correct_attendance_record,
    deactivate_staff,
    decide_leave_request,
    decide_refund,
    generate_batch_reports,
    generate_invoice_for_student,
    generate_report_pdf,
    generate_transcript,
    get_student_payment_records,
    get_children_for_guardian,
    get_dashboard_url_for_role,
    get_grade_for_mark,
    grade_quiz_short_answer,
    log_audit,
    mark_attendance,
    mark_notification_read,
    reactivate_staff,
    record_assessment_marks,
    record_teacher_markbook_marks,
    record_login,
    record_payment,
    record_family_payment,
    update_family_payment,
    assign_fee_structure_to_class,
    build_parent_academic_history,
    build_student_financial_history,
    create_assessments_for_structure,
    create_timetable_slot,
    record_staff_attendance,
    send_notification,
    register_student,
    render_report_html,
    submit_assignment,
    submit_leave_request,
    transition_assessment_workflow,
    verify_transcript,
)
from .timetable import (
    generate_curriculum_periods,
    generate_subject_timetable,
)


def _timetable_pdf_response(request, *, context, filename, title, timetable_kind):
    from django.template.loader import render_to_string
    from django.utils.text import slugify
    from weasyprint import HTML

    context = {
        **context, "pdf_title": title, "timetable_kind": timetable_kind,
        "school_logo": _school_logo_data_uri(context.get("school")),
        "generated_at": timezone.localtime(),
    }
    html = render_to_string("reports/timetable.html", context, request=request)
    pdf = HTML(string=html, base_url=request.build_absolute_uri("/")).write_pdf()
    safe_filename = slugify(filename) or "school-timetable"
    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{safe_filename}.pdf"'
    return response


class SchoolLogoView(View):
    """Serve only a school's public logo via its configured durable storage."""

    def get(self, request, school_id):
        school = get_object_or_404(School, pk=school_id)
        if not school.logo:
            raise Http404("School logo not found.")
        try:
            logo_file = school.logo.open("rb")
        except (FileNotFoundError, OSError):
            raise Http404("School logo not found.")
        except ClientError as exc:
            # S3-compatible storage reports missing objects as ClientError,
            # while configuration/network failures should remain visible.
            if exc.response.get("Error", {}).get("Code") in {
                "NoSuchKey", "404", "NotFound",
            }:
                raise Http404("School logo not found.") from exc
            raise
        import mimetypes
        response = FileResponse(
            logo_file,
            content_type=mimetypes.guess_type(school.logo.name)[0] or "application/octet-stream",
        )
        response["Cache-Control"] = "public, max-age=31536000, immutable"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class LoginView(DjangoLoginView):
    """Wraps Django's built-in LoginView to also write LoginHistory/AuditLog
    entries (spec §5 'View login history', §27 audit logging) and enforce
    a per-IP rate limit on failed attempts (spec §27 'Rate limiting where
    appropriate') — the login form is the most direct brute-force/
    credential-stuffing target in the whole application."""

    template_name = "registration/login.html"
    redirect_authenticated_user = True

    def get_success_url(self):
        if self.request.user.must_change_password:
            return reverse("dashboard:password_change")
        return super().get_success_url()

    MAX_FAILED_ATTEMPTS = 5
    LOCKOUT_WINDOW_SECONDS = 300  # 5 minutes

    def _client_ip(self) -> str:
        forwarded = self.request.META.get("HTTP_X_FORWARDED_FOR")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return self.request.META.get("REMOTE_ADDR", "unknown")

    def _lockout_cache_key(self) -> str:
        return f"login_failed_attempts:{self._client_ip()}"

    def dispatch(self, request, *args, **kwargs):
        from django.core.cache import cache

        attempts = cache.get(self._lockout_cache_key(), 0)
        if attempts >= self.MAX_FAILED_ATTEMPTS:
            return render(
                request, "registration/login_locked.html",
                {"retry_after_seconds": self.LOCKOUT_WINDOW_SECONDS}, status=429,
            )
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        from django.core.cache import cache

        school = getattr(self.request, "school", None)
        if school is not None and not user_can_access_school(form.get_user(), school):
            # Keep the response deliberately generic: do not disclose whether
            # this username exists in another school's tenant.
            form.add_error(None, "Unable to sign in with these credentials.")
            return self.form_invalid(form)

        cache.delete(self._lockout_cache_key())  # successful login clears the counter
        response = super().form_valid(form)
        record_login(user=form.get_user(), request=self.request, was_successful=True)
        return response

    def form_invalid(self, form):
        from django.core.cache import cache

        key = self._lockout_cache_key()
        attempts = cache.get(key, 0) + 1
        cache.set(key, attempts, timeout=self.LOCKOUT_WINDOW_SECONDS)

        # Only log a failed attempt if a real user was targeted, to avoid
        # creating noise/PII rows for arbitrary junk usernames.
        username = form.data.get("username")
        if username:
            user = User.objects.filter(username=username).first()
            if user:
                record_login(user=user, request=self.request, was_successful=False)
        return super().form_invalid(form)


class LogoutView(View):
    """End the browser session and return the user to the login page.

    The dashboard profile menu uses a normal link, so GET must be supported
    for that click to work across every dashboard base template. POST is also
    accepted for clients that choose the form-based logout pattern.
    """

    def _logout(self, request):
        if request.session.session_key:
            from django.core.cache import cache
            cache.delete(f"browser-idle:{request.session.session_key}")
        auth_logout(request)
        return redirect("dashboard:login")

    def get(self, request):
        return self._logout(request)

    def post(self, request):
        return self._logout(request)


class ForcedPasswordChangeView(LoginRequiredMixin, View):
    template_name = "registration/force_password_change.html"
    login_url = "dashboard:login"

    def get(self, request):
        if not request.user.must_change_password:
            return redirect("dashboard:home")
        return render(request, self.template_name)

    def post(self, request):
        if not request.user.must_change_password:
            return redirect("dashboard:home")
        password = request.POST.get("new_password", "")
        confirmation = request.POST.get("confirm_password", "")
        errors = []
        if password != confirmation:
            errors.append("The passwords do not match.")
        try:
            validate_password(password, user=request.user)
        except ValidationError as exc:
            errors.extend(exc.messages)
        if errors:
            return render(request, self.template_name, {"errors": errors}, status=400)
        request.user.set_password(password)
        request.user.must_change_password = False
        request.user.save(update_fields=["password", "must_change_password", "updated_at"])
        update_session_auth_hash(request, request.user)
        return redirect("dashboard:home")


class KeepAliveView(LoginRequiredMixin, View):
    login_url = "dashboard:login"

    def post(self, request):
        return JsonResponse({"active": True})


class DashboardRouterView(LoginRequiredMixin, RedirectView):
    """Post-login landing point. Redirects each user to the dashboard that
    matches their role (spec §4 System User Types) instead of one shared
    dashboard, per the multi-dashboard structure §5-§19 describe.
    LoginRequiredMixin sends anonymous visitors to LOGIN_URL first —
    without it, `request.user` is an AnonymousUser with no `.role`."""

    permanent = False
    login_url = "dashboard:login"

    def get_redirect_url(self, *args, **kwargs):
        return get_dashboard_url_for_role(self.request.user)


class GlobalSearchView(LoginRequiredMixin, View):
    """Search system records using role-scoped querysets only."""
    template_name = "dashboard/search_results.html"

    def get(self, request):
        query = request.GET.get("q", "").strip()[:100]
        user = request.user
        role = user.role
        results = []
        normalized_query = " ".join(query.casefold().split())
        # Let users search by the name of a record type as well as its fields.
        # These switches only broaden a queryset that has already been scoped
        # to the user's RBAC boundary below.
        search_students = normalized_query in {"student", "students", "learner", "learners", "pupil", "pupils"}

        def add(queryset, *, kind, title, detail, url, limit=8):
            for obj in queryset[:limit]:
                results.append({
                    "kind": kind, "title": title(obj), "detail": detail(obj),
                    "url": url(obj),
                })

        if len(query) >= 2:
            text_q = Q(user__first_name__icontains=query) | Q(user__last_name__icontains=query) \
                | Q(user__username__icontains=query) | Q(admission_number__icontains=query) \
                | Q(current_class__name__icontains=query) \
                | Q(current_class__curriculum__name__icontains=query) \
                | Q(current_class__curriculum__code__icontains=query)
            own_student_ids = []
            class_subjects = ClassSubject.objects.none()

            if role == User.Role.SUPER_ADMIN:
                students = (Student.objects.all() if search_students else Student.objects.filter(text_q)).select_related("user", "school", "current_class")
                staff_records = Staff.objects.filter(
                    Q(staff_id__icontains=query) | Q(job_title__icontains=query)
                    | Q(user__first_name__icontains=query) | Q(user__last_name__icontains=query)
                ).select_related("user", "school")
                classes = Class.objects.filter(
                    Q(name__icontains=query) | Q(curriculum__name__icontains=query)
                    | Q(curriculum__code__icontains=query)
                ).select_related("school", "curriculum")
                invoices = Invoice.objects.filter(
                    Q(invoice_number__icontains=query) | Q(student__admission_number__icontains=query)
                ).select_related("student__user", "school")
                payment_qs = Payment.objects.filter(
                    Q(payment_number__icontains=query) | Q(gateway_reference__icontains=query)
                ).select_related("invoice__student__user", "family_guardian", "invoice__school")
                student_url = lambda obj: reverse("dashboard:super_admin_users")
                invoice_url = lambda obj: reverse("dashboard:super_admin")
                payment_url = invoice_url
                add(staff_records, kind="Staff", title=lambda obj: obj.user.get_full_name() or obj.staff_id,
                    detail=lambda obj: f"{obj.school.name} · {obj.staff_id}",
                    url=lambda obj: reverse("dashboard:super_admin_users"))
                add(classes, kind="Class", title=lambda obj: obj.display_name,
                    detail=lambda obj: obj.school.name,
                    url=lambda obj: reverse("dashboard:super_admin_school_config"))
            elif role in {User.Role.PARENT, User.Role.STUDENT}:
                if role == User.Role.PARENT:
                    children = get_children_for_guardian(guardian_user=user).select_related("user", "current_class")
                else:
                    children = Student.objects.filter(user=user).select_related("user", "current_class")
                own_student_ids = list(children.values_list("pk", flat=True))
                students = children if search_students else children.filter(text_q)
                class_subjects = ClassSubject.objects.filter(
                    enrollments__student_id__in=own_student_ids,
                ).distinct().select_related("class_group", "subject")
                subject_matches = class_subjects.filter(subject__name__icontains=query)
                subject_url = lambda obj: reverse("dashboard:parent_child_academic", args=[own_student_ids[0]]) \
                    if role == User.Role.PARENT and own_student_ids else reverse("dashboard:student_academic")
                add(subject_matches, kind="Subject", title=lambda obj: obj.subject.name,
                    detail=lambda obj: obj.class_group.display_name, url=subject_url)
                assessment_qs = Assessment.objects.filter(
                    class_subject__in=class_subjects,
                    workflow_status=Assessment.WorkflowStatus.PUBLISHED,
                ).filter(Q(title__icontains=query) | Q(class_subject__subject__name__icontains=query)) \
                    .select_related("class_subject__subject", "class_subject__class_group", "term")
                if role == User.Role.PARENT:
                    student_url = lambda obj: reverse("dashboard:parent_child_academic", args=[obj.pk])
                    assessment_url = lambda obj: reverse("dashboard:parent_child_academic", args=[
                        obj.class_subject.enrollments.filter(student_id__in=own_student_ids).values_list("student_id", flat=True).first()
                    ])
                else:
                    student_url = lambda obj: reverse("dashboard:student_academic")
                    assessment_url = lambda obj: reverse("dashboard:student_academic")
                add(assessment_qs, kind="Assessment", title=lambda obj: obj.title,
                    detail=lambda obj: f"{obj.class_subject.class_group.display_name} · {obj.class_subject.subject.name} · {obj.term}",
                    url=assessment_url)
                invoices = Invoice.objects.filter(student_id__in=own_student_ids).filter(
                    Q(invoice_number__icontains=query) | Q(student__admission_number__icontains=query)
                    | Q(student__user__first_name__icontains=query) | Q(student__user__last_name__icontains=query)
                ).select_related("student__user", "school")
                if role == User.Role.PARENT:
                    invoice_url = lambda obj: reverse("dashboard:parent_child_finance", args=[obj.student_id])
                else:
                    invoice_url = lambda obj: reverse("dashboard:student_finance")
                payments = Payment.objects.filter(
                    Q(invoice__student_id__in=own_student_ids)
                    | Q(allocations__invoice__student_id__in=own_student_ids),
                ).filter(Q(payment_number__icontains=query) | Q(gateway_reference__icontains=query)) \
                    .select_related("invoice__student__user", "family_guardian").distinct()
                payment_qs = payments
                payment_url = lambda obj: (
                    reverse("dashboard:parent_child_finance", args=[obj.invoice.student_id])
                    if role == User.Role.PARENT and obj.invoice_id
                    else reverse("dashboard:student_finance")
                    if role == User.Role.STUDENT
                    else reverse("dashboard:parent_dashboard")
                )
            elif role == User.Role.TEACHER:
                staff = Staff.objects.filter(user=user).first()
                assignments = TeachingAssignment.objects.filter(teacher=staff) if staff else TeachingAssignment.objects.none()
                class_subjects = ClassSubject.objects.filter(
                    teaching_assignments__in=assignments,
                ).distinct().select_related("class_group", "subject")
                students = Student.objects.filter(
                    enrollments__class_subject__in=class_subjects,
                )
                if not search_students:
                    students = students.filter(text_q)
                students = students.select_related("user", "current_class").distinct()
                assessments = Assessment.objects.filter(
                    class_subject__in=class_subjects,
                ).filter(Q(title__icontains=query) | Q(class_subject__subject__name__icontains=query)) \
                    .select_related("class_subject__subject", "class_subject__class_group", "term")
                add(assessments, kind="Assessment", title=lambda obj: obj.title,
                    detail=lambda obj: f"{obj.class_subject.class_group.display_name} · {obj.class_subject.subject.name} · {obj.term}",
                    url=lambda obj: reverse("dashboard:teacher_marks_entry", args=[obj.pk]))
                class_matches = class_subjects.filter(
                    Q(class_group__name__icontains=query)
                    | Q(class_group__curriculum__name__icontains=query)
                    | Q(class_group__curriculum__code__icontains=query)
                    | Q(subject__name__icontains=query)
                )
                add(class_matches, kind="Class / Subject",
                    title=lambda obj: f"{obj.class_group.display_name} · {obj.subject.name}",
                    detail=lambda obj: "Your teaching assignment",
                    url=lambda obj: reverse("dashboard:teacher_class_roster", args=[obj.pk]))
                student_url = lambda obj: reverse("dashboard:teacher_classes")
                invoices = Invoice.objects.none()
                payment_qs = Payment.objects.none()
            else:
                try:
                    school = user.staff_profile.school
                except Staff.DoesNotExist:
                    school = None
                if school is None and role in {
                    User.Role.MANAGER, User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL,
                    User.Role.FINANCE_MANAGER,
                }:
                    school = (
                        AcademicAdminRequiredMixin().get_school(request)
                        if role in {User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL}
                        else FinanceRequiredMixin().get_school(request)
                    )
                if school:
                    invoice_scope = Invoice.objects.filter(school=school)
                    payment_scope = Payment.objects.filter(
                        Q(invoice__school=school) | Q(family_guardian__school=school)
                    ).distinct()
                    invoices = invoice_scope.filter(
                        Q(invoice_number__icontains=query) | Q(student__admission_number__icontains=query)
                        | Q(student__user__first_name__icontains=query) | Q(student__user__last_name__icontains=query)
                    ).select_related("student__user")
                    payment_qs = payment_scope.filter(
                        Q(payment_number__icontains=query) | Q(gateway_reference__icontains=query)
                    ).select_related("invoice__student__user", "family_guardian")
                    invoice_url = lambda obj: reverse("dashboard:finance_invoice_detail", args=[obj.pk])
                    payment_url = lambda obj: reverse("dashboard:finance_family_payment")
                    if role == User.Role.PRINCIPAL:
                        students = Student.objects.filter(school=school)
                        if not search_students:
                            students = students.filter(text_q)
                        students = students.select_related("user", "current_class")
                        staff_records = Staff.objects.filter(
                            school=school, user__role=User.Role.TEACHER,
                        ).filter(
                            Q(staff_id__icontains=query) | Q(job_title__icontains=query)
                            | Q(user__first_name__icontains=query) | Q(user__last_name__icontains=query)
                        ).select_related("user")
                        classes = Class.objects.filter(school=school).filter(
                            Q(name__icontains=query) | Q(curriculum__name__icontains=query)
                            | Q(curriculum__code__icontains=query)
                        ).select_related("curriculum")
                        subjects = Subject.objects.filter(school=school, name__icontains=query)
                        student_url = lambda obj: reverse("dashboard:academic_admin_student_detail", args=[obj.pk])
                        add(staff_records, kind="Teacher", title=lambda obj: obj.user.get_full_name() or obj.staff_id,
                            detail=lambda obj: f"{obj.staff_id} · {obj.job_title}",
                            url=lambda obj: reverse("dashboard:staff_admin_staff_list") + "?teachers=1")
                        add(classes, kind="Class", title=lambda obj: obj.display_name,
                            detail=lambda obj: "School class", url=lambda obj: reverse("dashboard:principal_configuration"))
                        add(subjects, kind="Subject", title=lambda obj: obj.name,
                            detail=lambda obj: obj.code, url=lambda obj: reverse("dashboard:principal_configuration"))
                        invoices = Invoice.objects.none()
                        payment_qs = Payment.objects.none()
                        invoice_url = lambda obj: reverse("dashboard:home")
                        payment_url = invoice_url
                    elif role == User.Role.DEPUTY_PRINCIPAL:
                        students = Student.objects.none()
                        staff_records = Staff.objects.filter(
                            school=school, user__role=User.Role.TEACHER,
                        ).filter(
                            Q(staff_id__icontains=query) | Q(job_title__icontains=query)
                            | Q(user__first_name__icontains=query) | Q(user__last_name__icontains=query)
                        ).select_related("user")
                        assignments = TeachingAssignment.objects.filter(
                            teacher__school=school, teacher__user__role=User.Role.TEACHER,
                            is_active=True,
                        ).select_related("class_subject__class_group", "class_subject__subject", "teacher__user")
                        class_subjects = ClassSubject.objects.filter(
                            teaching_assignments__in=assignments,
                        ).distinct().select_related("class_group", "subject")
                        add(staff_records, kind="Teacher", title=lambda obj: obj.user.get_full_name() or obj.staff_id,
                            detail=lambda obj: f"{obj.staff_id} · {obj.job_title}",
                            url=lambda obj: reverse("dashboard:staff_admin_staff_list") + "?teachers=1")
                        add(class_subjects.filter(
                            Q(class_group__name__icontains=query) | Q(subject__name__icontains=query)
                        ), kind="Class / Subject",
                            title=lambda obj: f"{obj.class_group.display_name} · {obj.subject.name}",
                            detail=lambda obj: "Teacher assignment",
                            url=lambda obj: reverse("dashboard:principal_timetable"))
                        assessments = Assessment.objects.filter(
                            class_subject__in=class_subjects,
                        ).filter(Q(title__icontains=query) | Q(class_subject__subject__name__icontains=query))
                        add(assessments, kind="Assessment", title=lambda obj: obj.title,
                            detail=lambda obj: f"{obj.class_subject.class_group.display_name} · {obj.class_subject.subject.name}",
                            url=lambda obj: reverse("dashboard:principal_timetable"))
                        student_url = lambda obj: reverse("dashboard:staff_admin_workload")
                        invoices = Invoice.objects.none()
                        payment_qs = Payment.objects.none()
                        invoice_url = lambda obj: reverse("dashboard:home")
                        payment_url = invoice_url
                    elif role == User.Role.MANAGER:
                        students = Student.objects.filter(school=school)
                        if not search_students:
                            students = students.filter(text_q)
                        students = students.select_related("user", "current_class")
                        staff_records = Staff.objects.filter(school=school).filter(
                            Q(staff_id__icontains=query) | Q(job_title__icontains=query)
                            | Q(user__first_name__icontains=query) | Q(user__last_name__icontains=query)
                        ).select_related("user")
                        classes = Class.objects.filter(school=school).filter(
                            Q(name__icontains=query) | Q(curriculum__name__icontains=query)
                            | Q(curriculum__code__icontains=query)
                        ).select_related("curriculum")
                        subjects = Subject.objects.filter(school=school, name__icontains=query)
                        guardians = Guardian.objects.filter(school=school).filter(
                            Q(first_name__icontains=query) | Q(last_name__icontains=query)
                            | Q(phone_number__icontains=query) | Q(email__icontains=query)
                        )
                        student_url = lambda obj: reverse("dashboard:academic_admin_student_detail", args=[obj.pk])
                        add(staff_records, kind="Staff", title=lambda obj: obj.user.get_full_name() or obj.staff_id,
                            detail=lambda obj: f"{obj.staff_id} · {obj.job_title}",
                            url=lambda obj: reverse("dashboard:staff_admin_staff_list"))
                        add(classes, kind="Class", title=lambda obj: obj.display_name,
                            detail=lambda obj: "School class",
                            url=lambda obj: reverse("dashboard:principal_configuration"))
                        add(subjects, kind="Subject", title=lambda obj: obj.name,
                            detail=lambda obj: obj.code,
                            url=lambda obj: reverse("dashboard:principal_configuration"))
                        add(guardians, kind="Parent / Guardian",
                            title=lambda obj: f"{obj.first_name} {obj.last_name}",
                            detail=lambda obj: obj.phone_number,
                            url=lambda obj: reverse("dashboard:principal_parents"))
                    elif role == User.Role.FINANCE_MANAGER:
                        students = Student.objects.filter(
                            school=school, invoices__in=invoice_scope,
                        )
                        if not search_students:
                            students = students.filter(text_q)
                        students = students.select_related("user", "current_class").distinct()
                        guardians = Guardian.objects.filter(school=school).filter(
                            Q(first_name__icontains=query) | Q(last_name__icontains=query)
                            | Q(phone_number__icontains=query) | Q(email__icontains=query)
                        )
                        student_url = lambda obj: reverse("dashboard:finance_family_payment")
                        add(guardians, kind="Parent / Guardian",
                            title=lambda obj: f"{obj.first_name} {obj.last_name}",
                            detail=lambda obj: obj.phone_number,
                            url=lambda obj: reverse("dashboard:finance_family_payment"))
                    else:
                        students = Student.objects.none()
                        invoices = Invoice.objects.none()
                        payment_qs = Payment.objects.none()
                        student_url = lambda obj: reverse("dashboard:home")
                else:
                    students = Student.objects.none()
                    invoices = Invoice.objects.none()
                    payment_qs = Payment.objects.none()
                    student_url = lambda obj: reverse("dashboard:home")
                    invoice_url = student_url
                    payment_url = student_url

            add(students, kind="Student", title=lambda obj: obj.user.get_full_name() or obj.admission_number,
                detail=lambda obj: f"{obj.admission_number} · {obj.current_class or 'No class'}",
                url=student_url)
            if role != User.Role.TEACHER:
                add(invoices, kind="Invoice", title=lambda obj: obj.invoice_number,
                    detail=lambda obj: f"{obj.student.admission_number} · Ksh. {obj.total_amount:,.2f}", url=invoice_url)
                add(payment_qs, kind="Payment", title=lambda obj: obj.payment_number,
                    detail=lambda obj: f"Ksh. {obj.amount:,.2f} · {obj.get_status_display()}", url=payment_url)

        return render(request, self.template_name, {
            "query": query, "results": results[:40], "result_count": len(results),
        })


class ComingSoonView(TemplateView):
    """Placeholder landing page for roles whose dedicated dashboard hasn't
    been built yet (wired up incrementally as Phases 6-19 land)."""

    template_name = "dashboard/coming_soon.html"


class AccountLockedView(TemplateView):
    template_name = "dashboard/account_locked.html"


class SuperAdminDashboardView(RoleRequiredMixin, TemplateView):
    """Spec §5 Super Admin Dashboard — top-level stat cards. Detailed
    sub-pages (user management, school configuration, audit log browser)
    are separate views added as those workflows are built out.

    Finance and Attendance cards were placeholder text ("module pending")
    left over from Phase 4, written before those modules existed
    (Phase 6 attendance, Phase 12/19 finance). Fixed here to show real
    aggregates via the same service functions the Finance/Academic Admin
    dashboards already use — no new business logic, just wiring."""

    template_name = "dashboard/super_admin.html"
    allowed_roles = [User.Role.SUPER_ADMIN]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        from .models import School
        schools = School.objects.all().order_by("name")
        financial_summaries = [compute_school_financial_summary(school=school) for school in schools]
        attendance_summaries = [compute_school_attendance_summary(school=school) for school in schools]
        financial_summary = {
            "total_billed": sum((item["total_billed"] for item in financial_summaries), Decimal("0")),
            "total_collected": sum((item["total_collected"] for item in financial_summaries), Decimal("0")),
            "outstanding_balance": sum((item["outstanding_balance"] for item in financial_summaries), Decimal("0")),
            "arrears": sum((item["arrears"] for item in financial_summaries), Decimal("0")),
            "overdue_invoice_count": sum(item["overdue_invoice_count"] for item in financial_summaries),
            "unpaid_invoice_count": sum(item["unpaid_invoice_count"] for item in financial_summaries),
        }
        total_attendance = sum(item["total_records"] for item in attendance_summaries)
        present_attendance = sum(item["present_count"] for item in attendance_summaries)
        attendance_summary = {
            "window_days": 30,
            "total_records": total_attendance,
            "present_count": present_attendance,
            "attendance_rate_percent": round((present_attendance / total_attendance) * 100, 1) if total_attendance else None,
        }
        current_years = AcademicYear.objects.filter(is_current=True).order_by("school__name", "name")
        current_terms = Term.objects.filter(is_current=True).order_by("academic_year__school__name", "name")

        from django.db.models import Count, Q as _Q
        school_stats = {}
        for row in School.objects.all().annotate(
            _students=Count("students", filter=_Q(students__is_active=True), distinct=True),
            _staff=Count("staff_members", filter=_Q(staff_members__is_active=True), distinct=True),
            _classes=Count("classes", filter=_Q(classes__is_active=True), distinct=True),
        ).values("pk", "name", "_students", "_staff", "_classes"):
            school_stats[row["pk"]] = row

        context.update(
            {
                "total_students": sum(s.get("_students", 0) for s in school_stats.values()),
                "total_staff": sum(s.get("_staff", 0) for s in school_stats.values()),
                "active_classes": sum(s.get("_classes", 0) for s in school_stats.values()),
                "current_academic_year": current_years.first(),
                "current_term": current_terms.first(),
                "current_academic_years": current_years,
                "current_terms": current_terms,
                "schools": schools,
                "financial_summary": financial_summary,
                "attendance_summary": attendance_summary,
                "school_chart": [
                    {
                        "name": school.name,
                        "primary_color": school.primary_color,
                        "secondary_color": school.secondary_color,
                        "students": school_stats.get(school.pk, {}).get("_students", 0),
                        "staff": school_stats.get(school.pk, {}).get("_staff", 0),
                        "classes": school_stats.get(school.pk, {}).get("_classes", 0),
                        "collected": float(financial_summaries[index]["total_collected"]),
                        "outstanding": float(financial_summaries[index]["outstanding_balance"]),
                        "attendance": attendance_summaries[index]["attendance_rate_percent"] or 0,
                    }
                    for index, school in enumerate(schools)
                ],
                "recent_audit_logs": AuditLog.objects.select_related("actor")
                .order_by("-created_at")[:10],
            }
        )
        return context


def _scoped_report_card(request, report_card_id):
    queryset = ReportCard.objects.select_related("student__school", "term")
    user = request.user
    if user.is_superuser or user.role == User.Role.SUPER_ADMIN:
        return get_object_or_404(queryset, pk=report_card_id)
    if user.role in {User.Role.MANAGER, User.Role.PRINCIPAL}:
        school_id = Staff.objects.filter(user=user).values_list("school_id", flat=True).first()
        if school_id is None:
            raise Http404("Report card not found.")
        return get_object_or_404(
            queryset, pk=report_card_id,
            student__school_id=school_id,
        )
    if user.role == User.Role.TEACHER:
        return get_object_or_404(
            queryset, pk=report_card_id,
            student__enrollments__class_subject__teaching_assignments__teacher__user=user,
            student__enrollments__class_subject__teaching_assignments__term=F("term"),
            student__enrollments__class_subject__teaching_assignments__is_active=True,
        )
    if user.role == User.Role.STUDENT:
        return get_object_or_404(queryset, pk=report_card_id, student__user=user)
    if user.role == User.Role.PARENT:
        children = get_children_for_guardian(guardian_user=user)
        return get_object_or_404(queryset, pk=report_card_id, student__in=children)
    raise Http404("Report card not found.")


class ReportCardHTMLView(RoleRequiredMixin, View):
    """Spec §15 'HTML report' / 'Printable report' — renders the report in
    the browser; the person prints via the browser's own print dialog
    (Ctrl/Cmd+P), so no separate 'printable' code path is needed.

    Spec §17 lets students view their own report books; spec §18 lets
    parents view their children's. STUDENT/PARENT are allowed here, but
    only for their own (or their own child's) ReportCard — the ownership
    check below is what actually enforces that, not just the role."""

    allowed_roles = [
        User.Role.SUPER_ADMIN, User.Role.MANAGER, User.Role.PRINCIPAL,
        User.Role.TEACHER,
        User.Role.STUDENT, User.Role.PARENT,
    ]

    def get(self, request, report_card_id):
        report_card = _scoped_report_card(request, report_card_id)
        html = render_report_html(report_card=report_card)
        return HttpResponse(html)


class ReportCardPDFView(RoleRequiredMixin, View):
    """Spec §15 'PDF report' / 'Downloadable report'. Generates on first
    request if no PDF exists yet, then serves the stored file — repeat
    downloads don't re-render unless explicitly regenerated.

    Same student/parent ownership rule as ReportCardHTMLView above."""

    allowed_roles = [
        User.Role.SUPER_ADMIN, User.Role.MANAGER, User.Role.PRINCIPAL,
        User.Role.TEACHER,
        User.Role.STUDENT, User.Role.PARENT,
    ]

    def get(self, request, report_card_id):
        report_card = _scoped_report_card(request, report_card_id)
        if not report_card.pdf_file:
            generate_report_pdf(report_card=report_card, generated_by=request.user, request=request)
            report_card.refresh_from_db()

        response = HttpResponse(report_card.pdf_file.read(), content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="report_{report_card.student.admission_number}.pdf"'
        )
        return response


class BatchReportGenerateView(RoleRequiredMixin, View):
    """Spec §15 'Batch reports'. POST-only action endpoint — the
    class/term/template picker UI lands with the Academic Admin dashboard
    build-out; this is the working generation endpoint it will call."""

    allowed_roles = [User.Role.SUPER_ADMIN, User.Role.MANAGER, User.Role.PRINCIPAL]

    def post(self, request):
        filters = {}
        if not request.user.is_superuser and request.user.role != User.Role.SUPER_ADMIN:
            school = Staff.objects.filter(user=request.user).values_list("school", flat=True).first()
            if school is None:
                raise Http404("Report class not found.")
            filters = {"school": school}
        class_group = get_object_or_404(Class, pk=request.POST.get("class_id"), **filters)
        term = get_object_or_404(Term, pk=request.POST.get("term_id"), academic_year__school=class_group.school)
        template = get_object_or_404(ReportTemplate, pk=request.POST.get("template_id"), **filters)

        cards = generate_batch_reports(
            class_group=class_group, term=term, template=template,
            generated_by=request.user, request=request,
        )
        return HttpResponse(
            f"Generated {len(cards)} report(s) for {class_group} - {term}.",
            content_type="text/plain",
        )


class TranscriptGenerateAndDownloadView(RoleRequiredMixin, View):
    """Spec §16 'secure PDF documents'. Always generates a fresh transcript
    on request rather than serving a cached one — cumulative academic
    records must reflect every currently-published result, and each
    generation gets its own verification_code (spec §16 interpretation,
    see models.Transcript docstring).

    Spec §17 lets students view their own transcript — STUDENT is allowed
    here, but only for their own record."""

    allowed_roles = [
        User.Role.SUPER_ADMIN, User.Role.MANAGER, User.Role.PRINCIPAL,
        User.Role.STUDENT, User.Role.PARENT,
    ]

    def get(self, request, student_id):
        students = Student.objects.select_related("school")
        if request.user.role == User.Role.STUDENT:
            students = students.filter(user=request.user)
        elif request.user.role == User.Role.PARENT:
            students = students.filter(pk__in=get_children_for_guardian(guardian_user=request.user))
        elif request.user.role in {User.Role.MANAGER, User.Role.PRINCIPAL}:
            school_id = Staff.objects.filter(user=request.user).values_list("school_id", flat=True).first()
            students = students.filter(school_id=school_id) if school_id else students.none()
        student = get_object_or_404(students, pk=student_id)
        transcript = generate_transcript(
            student=student, generated_by=request.user, request=request
        )
        response = HttpResponse(transcript.pdf_file.read(), content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="transcript_{student.admission_number}.pdf"'
        )
        return response


class TranscriptVerifyView(View):
    """Public endpoint — spec §16's 'secure PDF documents' implies a third
    party (employer, other institution) should be able to confirm a
    transcript is genuine using only the code printed on it. Deliberately
    unauthenticated and deliberately minimal in what it discloses (no
    full mark list) to avoid leaking academic records to link-guessers."""

    def get(self, request, verification_code):
        result = verify_transcript(verification_code)
        if not result["valid"]:
            return HttpResponse("Invalid or unrecognized verification code.", status=404)
        lines = [
            "Transcript verified.",
            f"Student: {result['student_name']} ({result['admission_number']})",
            f"Issued: {result['generated_at']:%Y-%m-%d}",
            f"CGPA: {result['cgpa'] if result['cgpa'] is not None else '—'}",
            f"Status: {result['graduation_status']}",
        ]
        return HttpResponse("\n".join(lines), content_type="text/plain")



class StudentRequiredMixin(RoleRequiredMixin):
    allowed_roles = [User.Role.STUDENT, User.Role.PARENT]
    active_nav = None  # set per-view; drives sidebar active-link highlighting

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active"] = self.active_nav
        return context

    def get_student(self, request) -> Student:
        if request.user.role == User.Role.PARENT:
            child = get_children_for_guardian(guardian_user=request.user).select_related("user", "current_class").first()
            return child
        return get_object_or_404(Student, user=request.user)

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and request.user.role == User.Role.PARENT and not get_children_for_guardian(guardian_user=request.user).exists():
            if request.resolver_match.url_name != "student_dashboard":
                return redirect("dashboard:student_dashboard")
        return super().dispatch(request, *args, **kwargs)

    def get_current_term(self, student: Student) -> Term | None:
        return Term.objects.filter(
            academic_year__school=student.school, is_current=True
        ).first()


class StudentDashboardView(StudentRequiredMixin, TemplateView):
    """Overview landing page — one stat card per spec §17 category
    (Academic, LMS, Finance, Communication) with links to the four
    detail pages below."""

    template_name = "dashboard/student/overview.html"
    active_nav = "overview"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        student = self.get_student(self.request)
        if student is None:
            context.update({
                "student": None, "current_term": None, "average": None,
                "pending_assignments": 0,
                "account_summary": {"outstanding_balance": Decimal("0")},
                "unread_notifications": Notification.objects.filter(
                    recipient=self.request.user, is_read=False
                ).count(),
            })
            return context
        term = self.get_current_term(student)

        average = None
        if term is not None:
            class_subjects = ClassSubject.objects.filter(
                enrollments__student=student, enrollments__academic_year=term.academic_year
            ).distinct()
            # Only include subjects that actually have at least one graded
            # component (weight_covered > 0) — compute_weighted_average()
            # returns Decimal("0"), never None, for an ungraded subject, so
            # including every enrolled subject unconditionally would count
            # not-yet-assessed subjects as a real 0% and skew the average
            # down. This mirrors the same gate assemble_report_data()
            totals = []
            for cs in class_subjects:
                summary = compute_weighted_average(student, cs, term)
                if summary["weight_covered"] > 0:
                    totals.append(summary["weighted_total"])
            if totals:
                average = sum(totals) / len(totals)

        pending_assignments = Assignment.objects.filter(
            class_subject__enrollments__student=student, is_published=True,
        ).exclude(
            submissions__student=student
        ).distinct().count()

        account_summary = compute_student_account_summary(student=student)
        unread_notifications = 0  # Provided by context processor as unread_notification_count

        context.update({
            "student": student,
            "current_term": term,
            "average": average,
            "pending_assignments": pending_assignments,
            "account_summary": account_summary,
            "unread_notifications": unread_notifications,
        })
        return context


class SuperAdminRequiredMixin(RoleRequiredMixin):
    allowed_roles = [User.Role.SUPER_ADMIN]
    active_nav = None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active"] = self.active_nav
        return context

    def get_school(self, school_id=None):
        from .models import School
        return get_object_or_404(School, pk=school_id) if school_id else School.objects.first()


STAFF_ROLES = {
    User.Role.MANAGER, User.Role.FINANCE_MANAGER, User.Role.PRINCIPAL,
    User.Role.DEPUTY_PRINCIPAL, User.Role.TEACHER,
}


def _next_staff_id(school, user):
    candidate = f"STAFF-{user.pk}"
    if not Staff.objects.filter(school=school, staff_id=candidate).exists():
        return candidate
    index = 2
    while Staff.objects.filter(school=school, staff_id=f"{candidate}-{index}").exists():
        index += 1
    return f"{candidate}-{index}"


def _associate_user_with_school(*, user, school, role=None):
    role = role or user.role
    if role in STAFF_ROLES:
        profile, created = Staff.objects.get_or_create(
            user=user,
            defaults={
                "school": school, "staff_id": _next_staff_id(school, user),
                "job_title": user.get_role_display(), "date_hired": datetime.date.today(),
            },
        )
        if not created and profile.school_id != school.pk:
            profile.school = school
            profile.save(update_fields=["school", "updated_at"])
    elif role == User.Role.STUDENT:
        profile = Student.objects.filter(user=user).first()
        if profile:
            profile.school = school
            profile.save(update_fields=["school", "updated_at"])
    elif role == User.Role.PARENT:
        profile = Guardian.objects.filter(user=user).first()
        if profile:
            profile.school = school
            profile.save(update_fields=["school", "updated_at"])


class SuperAdminUsersView(SuperAdminRequiredMixin, TemplateView):
    template_name = "dashboard/super_admin/users.html"
    active_nav = "users"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        users = User.objects.all().order_by("-created_at")
        search = self.request.GET.get("q", "").strip()
        if search:
            from django.db.models import Q
            users = users.filter(Q(username__icontains=search) | Q(first_name__icontains=search) | Q(last_name__icontains=search) | Q(email__icontains=search))
        from django.core.paginator import Paginator
        paginator = Paginator(users, 25)
        page_obj = paginator.get_page(self.request.GET.get("page"))
        context.update({"users": page_obj, "page_obj": page_obj, "search": search, "roles": ACTIVE_ROLE_CHOICES, "schools": School.objects.all()})
        return context

    def post(self, request):
        action = request.POST.get("action")
        if action == "create":
            username = request.POST.get("username", "").strip()
            password = request.POST.get("password", "")
            role = request.POST.get("role", "")
            school_id = request.POST.get("school_id")
            if not username or not password or role not in ACTIVE_ROLE_VALUES:
                return HttpResponseForbidden("Username, password, and an active role are required.")
            school = get_object_or_404(School, pk=school_id) if school_id else None
            if role != User.Role.SUPER_ADMIN and school is None:
                return HttpResponseForbidden("A school is required for this role.")
            try:
                with transaction.atomic():
                    new_user = User.objects.create_user(
                        username=username, password=password,
                        first_name=request.POST.get("first_name", "").strip(),
                        last_name=request.POST.get("last_name", "").strip(),
                        email=request.POST.get("email", "").strip(),
                        role=role, phone_number=request.POST.get("phone_number", "").strip(),
                        must_change_password=True,
                    )
                    if school:
                        if role in STAFF_ROLES:
                            Staff.objects.create(
                                user=new_user, school=school,
                                staff_id=request.POST.get("staff_id", "").strip() or _next_staff_id(school, new_user),
                                job_title=request.POST.get("job_title", "").strip() or new_user.get_role_display(),
                                date_hired=datetime.date.today(),
                            )
                        elif role == User.Role.STUDENT:
                            admission = request.POST.get("admission_number", "").strip() or f"STU-{new_user.pk}"
                            gender = request.POST.get("gender", "")
                            if gender not in Student.Gender.values:
                                raise ValueError("Select Male, Female, or Other for student gender.")
                            Student.objects.create(user=new_user, school=school, admission_number=admission, admission_date=datetime.date.today(), gender=gender)
                        elif role == User.Role.PARENT:
                            Guardian.objects.create(user=new_user, school=school, first_name=new_user.first_name or username, last_name=new_user.last_name, relationship=request.POST.get("relationship", "Parent"), phone_number=new_user.phone_number)
            except (IntegrityError, ValueError) as exc:
                return HttpResponseForbidden(str(exc))
            log_audit(actor=request.user, action=AuditLog.Action.CREATE, request=request, target_model="User", target_object_id=new_user.pk, description=f"Created {new_user.username} and associated the account with {school or 'all schools'}.")
            return redirect("dashboard:super_admin_users")
        user = get_object_or_404(User, pk=request.POST.get("user_id"))
        if user.pk == request.user.pk and action in {"lock", "deactivate", "role"}:
            return HttpResponseForbidden("You cannot disable or change your own super-admin account.")
        previous = {"is_active": user.is_active, "is_locked": user.is_locked, "role": user.role}
        if action == "assign_school":
            school = get_object_or_404(School, pk=request.POST.get("school_id"))
            _associate_user_with_school(user=user, school=school)
            log_audit(actor=request.user, action=AuditLog.Action.UPDATE, request=request, target_model="User", target_object_id=user.pk, description=f"Associated {user.username} with {school.name}.")
            return redirect("dashboard:super_admin_users")
        if action == "username":
            username = request.POST.get("username", "").strip()
            if not username:
                return HttpResponseForbidden("Username is required.")
            user.username = username
            try:
                user.save(update_fields=["username", "updated_at"])
            except IntegrityError:
                return HttpResponseForbidden("That username is already in use.")
            log_audit(actor=request.user, action=AuditLog.Action.UPDATE, request=request, target_model="User", target_object_id=user.pk, description=f"Changed username for account {user.pk}.")
            return redirect("dashboard:super_admin_users")
        if action == "profile":
            user.first_name = request.POST.get("first_name", "").strip()
            user.last_name = request.POST.get("last_name", "").strip()
            user.email = request.POST.get("email", "").strip()
            user.phone_number = request.POST.get("phone_number", "").strip()
            user.save(update_fields=["first_name", "last_name", "email", "phone_number", "updated_at"])
            log_audit(
                actor=request.user, action=AuditLog.Action.UPDATE, request=request,
                target_model="User", target_object_id=user.pk,
                description=f"Updated profile details for account {user.pk}.",
            )
            return redirect("dashboard:super_admin_users")
        if action == "reset_password":
            password = request.POST.get("password", "")
            if len(password) < 8:
                return HttpResponseForbidden("Temporary password must be at least 8 characters.")
            user.set_password(password)
            user.must_change_password = True
            user.save(update_fields=["password", "must_change_password", "updated_at"])
            log_audit(actor=request.user, action=AuditLog.Action.PASSWORD_RESET, request=request, target_model="User", target_object_id=user.pk, description=f"Issued a temporary password for account {user.pk}; password change required at next sign-in.")
            return redirect("dashboard:super_admin_users")
        if action == "lock":
            user.is_locked = True
            audit_action = AuditLog.Action.LOCK
        elif action == "unlock":
            user.is_locked = False
            audit_action = AuditLog.Action.UNLOCK
        elif action in {"activate", "deactivate"}:
            user.is_active = action == "activate"
            audit_action = AuditLog.Action.UPDATE
        elif action == "role":
            role = request.POST.get("role")
            if role not in ACTIVE_ROLE_VALUES:
                return HttpResponseForbidden("That role is inactive and cannot be assigned.")
            user.role = role
            audit_action = AuditLog.Action.ROLE_CHANGE
        else:
            return HttpResponseForbidden("Unsupported user action.")
        user.save(update_fields=["is_active", "is_locked", "role", "updated_at"])
        log_audit(actor=request.user, action=audit_action, request=request, target_model="User", target_object_id=user.pk, description=f"Updated account {user.username}.", previous_value=previous, new_value={"is_active": user.is_active, "is_locked": user.is_locked, "role": user.role})
        return redirect("dashboard:super_admin_users")


class SuperAdminSchoolConfigView(SuperAdminRequiredMixin, TemplateView):
    template_name = "dashboard/super_admin/school_config.html"
    active_nav = "school_config"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from .models import School
        context["schools"] = School.objects.all().order_by("name")
        return context

    def post(self, request):
        from .models import School
        action = request.POST.get("action", "update")
        school = get_object_or_404(School, pk=request.POST.get("school_id")) if action == "update" and request.POST.get("school_id") else (School.objects.first() if action == "update" else School())
        previous = {"name": school.name, "code": school.code, "motto": school.motto, "address": school.address, "phone_number": school.phone_number, "email": school.email, "enable_position_ranking": school.enable_position_ranking}
        school.name = request.POST.get("name", "").strip()
        school.short_name = request.POST.get("short_name", "").strip()
        school.code = request.POST.get("code", "").strip()
        school.subdomain = request.POST.get("subdomain", "").strip().lower() or None
        school.motto = request.POST.get("motto", "").strip()
        school.address = request.POST.get("address", "").strip()
        school.phone_number = request.POST.get("phone_number", "").strip()
        school.email = request.POST.get("email", "").strip()
        school.primary_color = request.POST.get("primary_color", "").strip() or school.primary_color
        school.secondary_color = request.POST.get("secondary_color", "").strip() or school.secondary_color
        school.established_date = request.POST.get("established_date") or None
        school.enable_position_ranking = request.POST.get("enable_position_ranking") == "on"
        if action == "create" or "is_active" in request.POST:
            school.is_active = request.POST.get("is_active") == "on"
        if not school.name or not school.code:
            return HttpResponseForbidden("School name and code are required.")
        if action == "create" and not school.subdomain:
            return HttpResponseForbidden("A school subdomain is required.")
        try:
            if request.FILES.get("logo"):
                school.logo = request.FILES["logo"]
            school.full_clean()
            school.save()
        except Exception as exc:
            return HttpResponseForbidden(str(exc))
        log_audit(actor=request.user, action=AuditLog.Action.CREATE if action == "create" else AuditLog.Action.UPDATE, request=request, target_model="School", target_object_id=school.pk, description=f"{'Created' if action == 'create' else 'Updated'} school configuration for {school.name}.", previous_value=previous if action == "update" else {}, new_value={"name": school.name, "code": school.code, "motto": school.motto, "address": school.address, "phone_number": school.phone_number, "email": school.email, "enable_position_ranking": school.enable_position_ranking, "is_active": school.is_active})
        return redirect("dashboard:super_admin_school_config")


class SuperAdminAuditLogsView(SuperAdminRequiredMixin, TemplateView):
    template_name = "dashboard/super_admin/audit_logs.html"
    active_nav = "audit_logs"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        logs = AuditLog.objects.select_related("actor").all()
        search = self.request.GET.get("q", "").strip()
        action = self.request.GET.get("action", "").strip()
        if search:
            from django.db.models import Count, Q
            logs = logs.filter(Q(description__icontains=search) | Q(target_model__icontains=search) | Q(target_object_id__icontains=search) | Q(actor__username__icontains=search))
        if action:
            logs = logs.filter(action=action)
        context.update({"audit_logs": logs[:250], "actions": AuditLog.Action.choices, "search": search, "selected_action": action})
        return context


class StudentAcademicView(StudentRequiredMixin, TemplateView):
    """Spec §17 Academic section: subjects, classes, results, grades,
    attendance. Report books/transcript/GPA/CGPA are separate downloadable
    documents (Phases 9-10) — this page links out to those rather than
    re-rendering their content inline."""

    template_name = "dashboard/student/academic.html"
    active_nav = "academic"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        student = self.get_student(self.request)
        term = self.get_current_term(student)

        subject_rows = []
        quiz_rows = []
        pending_tasks = []
        if term is not None:
            class_subjects = ClassSubject.objects.filter(
                enrollments__student=student, enrollments__academic_year=term.academic_year
            ).distinct().select_related("subject")
            grading_scheme = student.school.grading_schemes.filter(is_default=True).first()
            for cs in class_subjects:
                summary = compute_weighted_average(student, cs, term)
                completion = compute_student_subject_completion(
                    student=student, class_subject=cs, term=term
                )
                band = None
                if grading_scheme and summary["weight_covered"] > 0:
                    band = get_grade_for_mark(grading_scheme, summary["weighted_total"])
                subject_rows.append({
                    "subject": cs.subject.name,
                    "score": summary["weighted_total"],
                    "grade": band.grade if band else "-",
                    "is_complete": completion["is_complete"],
                    "completed_tasks": completion["completed_tasks"],
                    "total_tasks": completion["total_tasks"],
                })

                # Show exactly which records are preventing completion. New
                # CAT/exam tasks have a matching formal Assessment row and
                # interactive Quiz row; the Quiz is the actionable record,
                # so do not list the duplicate Assessment as another task.
                quizzes_for_subject = Quiz.objects.filter(
                    class_subject=cs, term=term, is_published=True
                )
                quiz_titles = quizzes_for_subject.values_list("title", flat=True)
                for assessment in Assessment.objects.filter(
                    class_subject=cs, term=term
                ).exclude(title__in=quiz_titles):
                    if not assessment.marks.filter(student=student).exists():
                        pending_tasks.append({
                            "subject": cs.subject.name,
                            "category": "Assessment",
                            "title": assessment.title,
                            "reason": "Mark not entered",
                        })

                for assignment in Assignment.objects.filter(
                    class_subject=cs, term=term, is_published=True
                ):
                    submission = assignment.submissions.filter(student=student).first()
                    if submission is None:
                        reason = "Not submitted"
                    elif submission.marks_obtained is None or submission.status != AssignmentSubmission.Status.GRADED:
                        reason = "Awaiting teacher grading"
                    else:
                        continue
                    pending_tasks.append({
                        "subject": cs.subject.name,
                        "category": "Assignment",
                        "title": assignment.title,
                        "reason": reason,
                        "assignment_id": assignment.pk,
                    })

                for quiz in quizzes_for_subject:
                    attempt = QuizAttempt.objects.filter(
                        quiz=quiz, student=student
                    ).order_by("-attempt_number").first()
                    if attempt is not None and attempt.is_fully_graded and attempt.total_score is not None:
                        continue
                    pending_tasks.append({
                        "subject": cs.subject.name,
                        "category": quiz.get_task_category_display(),
                        "title": quiz.title,
                        "reason": "Not attempted" if attempt is None else "Awaiting teacher grading",
                        "quiz_id": quiz.pk,
                    })

            # Quizzes are stored separately from official AssessmentMark rows.
            # Keep them separate from Current Term Results because quizzes have
            # no configured assessment-component weight, but expose their
            # teacher-assigned grades from the Academic page as well.
            quizzes = Quiz.objects.filter(
                class_subject__in=class_subjects,
                term=term,
                is_published=True,
            ).select_related("class_subject__subject")
            latest_attempts = {
                attempt.quiz_id: attempt
                for attempt in QuizAttempt.objects.filter(
                    student=student, quiz__in=quizzes
                ).order_by("attempt_number")
            }
            for quiz in quizzes:
                attempt = latest_attempts.get(quiz.pk)
                if attempt is None or not attempt.is_fully_graded:
                    continue
                maximum = quiz.max_marks or Decimal("100")
                percentage = (
                    (attempt.total_score / maximum * Decimal("100")).quantize(Decimal("0.01"))
                    if maximum > 0 and attempt.total_score is not None else None
                )
                band = (
                    get_grade_for_mark(grading_scheme, percentage)
                    if grading_scheme and percentage is not None else None
                )
                quiz_rows.append({
                    "subject": quiz.class_subject.subject.name,
                    "title": quiz.title,
                    "score": attempt.total_score,
                    "maximum": maximum,
                    "percentage": percentage,
                    "grade": band.grade if band else "-",
                })

        report_cards = ReportCard.objects.filter(student=student).select_related("term")

        context.update({
            "student": student,
            "current_term": term,
            "subject_rows": subject_rows,
            "quiz_rows": quiz_rows,
            "pending_tasks": pending_tasks,
            "report_cards": report_cards,
            "academic_history": build_parent_academic_history(student=student),
        })
        return context


class StudentLMSView(StudentRequiredMixin, TemplateView):
    """Spec §17 LMS section: course materials, assignments, quizzes,
    submission history, feedback."""

    template_name = "dashboard/student/lms.html"
    active_nav = "lms"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        student = self.get_student(self.request)
        term = self.get_current_term(student)

        class_subjects = ClassSubject.objects.filter(
            enrollments__student=student,
            enrollments__academic_year=term.academic_year if term else None,
        ).distinct() if term else ClassSubject.objects.none()

        materials = CourseMaterial.objects.filter(
            class_subject__in=class_subjects, is_published=True
        ).select_related("class_subject__subject") if term else CourseMaterial.objects.none()

        assignments = Assignment.objects.filter(
            class_subject__in=class_subjects, is_published=True
        ).select_related("class_subject__subject") if term else Assignment.objects.none()

        my_submissions = {
            s.assignment_id: s
            for s in AssignmentSubmission.objects.filter(student=student)
        }
        assignment_rows = [
            {"assignment": a, "submission": my_submissions.get(a.pk)} for a in assignments
        ]

        quizzes = Quiz.objects.filter(
            class_subject__in=class_subjects, is_published=True
        ).select_related("class_subject__subject") if term else Quiz.objects.none()

        my_attempts = {
            a.quiz_id: a
            for a in QuizAttempt.objects.filter(student=student).order_by("-attempt_number")
        }
        quiz_rows = [
            {"quiz": q, "attempt": my_attempts.get(q.pk)} for q in quizzes
        ]
        cats = Assessment.objects.filter(
            class_subject__in=class_subjects, is_published=True
        ).select_related("class_subject__subject", "component").order_by("-created_at") if term else Assessment.objects.none()

        context.update({
            "student": student,
            "current_term": term,
            "materials": materials,
            "assignment_rows": assignment_rows,
            "quiz_rows": quiz_rows,
            "cat_rows": [{"quiz": q, "attempt": my_attempts.get(q.pk)} for q in quizzes if q.task_category == Quiz.TaskCategory.CAT],
            "exam_rows": [{"quiz": q, "attempt": my_attempts.get(q.pk)} for q in quizzes if q.task_category == Quiz.TaskCategory.EXAM],
            "regular_quiz_rows": [{"quiz": q, "attempt": my_attempts.get(q.pk)} for q in quizzes if q.task_category == Quiz.TaskCategory.QUIZ],
            "task_sections": [
                ("CATs", [{"quiz": q, "attempt": my_attempts.get(q.pk)} for q in quizzes if q.task_category == Quiz.TaskCategory.CAT]),
                ("Exams", [{"quiz": q, "attempt": my_attempts.get(q.pk)} for q in quizzes if q.task_category == Quiz.TaskCategory.EXAM]),
                ("Quizzes", [{"quiz": q, "attempt": my_attempts.get(q.pk)} for q in quizzes if q.task_category == Quiz.TaskCategory.QUIZ]),
            ],
            "assessments": cats,
        })
        return context


class StudentSubmitAssignmentView(StudentRequiredMixin, View):
    """The one write action on this page — spec §17 explicitly lists
    'Upload submissions' as something students do. This is not modifying
    an official record; grading (a separate, staff-only action) is what
    produces the official mark."""

    def post(self, request, assignment_id):
        student = self.get_student(request)
        assignment = get_object_or_404(Assignment, pk=assignment_id, is_published=True)

        if timezone.now() > assignment.deadline and not assignment.overdue_reopened:
            return HttpResponseForbidden("This assignment is overdue and has not been reopened by the teacher.")

        submitted_file = request.FILES.get("submitted_file")
        submitted_text = request.POST.get("submitted_text", "").strip()
        required = assignment.submission_format
        has_file = submitted_file is not None
        has_text = bool(submitted_text)
        if (required == Assignment.SubmissionFormat.FILE_UPLOAD and not has_file) or \
                (required == Assignment.SubmissionFormat.TEXT_ENTRY and not has_text) or \
                (required == Assignment.SubmissionFormat.BOTH and not (has_file or has_text)):
            return HttpResponseForbidden("A submission file or answer is required for this assignment.")
        if submitted_file:
            try:
                validate_upload(submitted_file, validate_document_content, 10)
            except (FileValidationError, ValidationError) as exc:
                return HttpResponseForbidden(str(exc))
            # validate_upload renames the file to a fresh UUID before storage.

        try:
            submit_assignment(
                assignment=assignment, student=student,
                submitted_file=submitted_file,
                submitted_text=submitted_text,
                request=request,
            )
        except ValueError as exc:
            return HttpResponseForbidden(str(exc))

        return redirect("dashboard:student_lms")


class StudentQuizAttemptView(StudentRequiredMixin, View):
    template_name = "dashboard/student/quiz_attempt.html"

    def get_quiz(self, request, quiz_id):
        return get_object_or_404(
            Quiz.objects.prefetch_related("questions__options"),
            pk=quiz_id, is_published=True,
            class_subject__enrollments__student=self.get_student(request),
        )

    def get(self, request, quiz_id):
        quiz = self.get_quiz(request, quiz_id)
        student = self.get_student(request)
        attempts = QuizAttempt.objects.filter(quiz=quiz, student=student)
        if quiz.deadline and timezone.now() > quiz.deadline and not quiz.overdue_reopened:
            return HttpResponseForbidden("This task is overdue and has not been reopened by the teacher.")
        if attempts.count() >= quiz.max_attempts:
            return HttpResponseForbidden("You have used all allowed attempts for this task.")
        return render(request, self.template_name, {"quiz": quiz, "attempts": attempts})

    def post(self, request, quiz_id):
        quiz = self.get_quiz(request, quiz_id)
        student = self.get_student(request)
        if quiz.deadline and timezone.now() > quiz.deadline and not quiz.overdue_reopened:
            return HttpResponseForbidden("This task is overdue and has not been reopened by the teacher.")
        attempt_number = QuizAttempt.objects.filter(quiz=quiz, student=student).count() + 1
        if attempt_number > quiz.max_attempts:
            return HttpResponseForbidden("You have used all allowed attempts for this quiz.")
        answers = {}
        uploaded_file = request.FILES.get("quiz_file")
        typed_answer = False
        for question in quiz.questions.all():
            values = request.POST.getlist(f"question_{question.pk}")
            option_ids = [int(value) for value in values if value.isdigit()]
            text_answer = request.POST.get(f"question_{question.pk}", "").strip()
            typed_answer = typed_answer or bool(option_ids or text_answer)
            answers[question.pk] = {
                "option_ids": option_ids,
                "text": text_answer,
            }
        if quiz.submission_format == Quiz.SubmissionFormat.FILE_UPLOAD and not uploaded_file:
            return HttpResponseForbidden("Upload the required answer document before submitting.")
        if quiz.submission_format == Quiz.SubmissionFormat.TEXT_ENTRY and not typed_answer:
            return HttpResponseForbidden("Answer at least one question before submitting.")
        if quiz.submission_format == Quiz.SubmissionFormat.BOTH and not (uploaded_file or typed_answer):
            return HttpResponseForbidden("Type an answer or upload a document before submitting.")
        if uploaded_file:
            try:
                validate_upload(uploaded_file, validate_document_content, 25)
            except (FileValidationError, ValidationError) as exc:
                return HttpResponseForbidden(str(exc))
            if answers:
                answers[next(iter(answers))]["file"] = uploaded_file
        attempt = QuizAttempt.objects.create(quiz=quiz, student=student, attempt_number=attempt_number)
        from .services import submit_quiz_attempt
        submit_quiz_attempt(attempt=attempt, answers=answers)
        if quiz.created_by_id:
            send_notification(
                recipient=quiz.created_by.user,
                notification_type=Notification.NotificationType.SUBMISSION_RECEIVED,
                title=f"New {quiz.get_task_category_display()} submission",
                body=f"{student} submitted {quiz.title}.",
                related_model="Quiz", related_object_id=quiz.pk, request=request,
            )
        return redirect("dashboard:student_lms")


class StudentFinanceView(StudentRequiredMixin, TemplateView):
    """Spec §17 Finance section: fees, balance, invoices, receipts,
    payment history. This is the student's own account — showing full
    detail here is showing someone their own data, not a policy
    violation; §19/§23's 'do not expose financial info to unrelated
    staff' is a different boundary from 'a student sees their own bill'."""

    template_name = "dashboard/student/finance.html"
    active_nav = "finance"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        student = self.get_student(self.request)

        invoices = Invoice.objects.filter(student=student).order_by("-issue_date")
        payments = get_student_payment_records(student=student)
        account_summary = compute_student_account_summary(student=student)
        from django.db.models import Q
        fee_structures = FeeStructure.objects.none()
        if student.current_class_id:
            fee_structures = FeeStructure.objects.filter(
                school=student.school, academic_year__is_current=True, is_active=True,
            ).filter(Q(class_groups=student.current_class) | Q(class_group=student.current_class)) \
                .select_related("academic_year").distinct()

        context.update({
            "student": student,
            "invoices": invoices,
            "payments": payments,
            "account_summary": account_summary,
            "fee_structures": fee_structures,
            "financial_history": build_student_financial_history(student=student),
        })
        return context


class StudentCommunicationView(StudentRequiredMixin, TemplateView):
    """Spec §17 Communication section: announcements, notifications.
    'Messages' (private staff<->student messaging) has no backing model
    yet — Discussion/DiscussionReply (Phase 11) is course-level, not a
    general inbox. Flagged rather than fabricated; a dedicated messaging
    model is a reasonable follow-up phase."""

    template_name = "dashboard/student/communication.html"
    active_nav = "communication"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        student = self.get_student(self.request)

        announcements = Announcement.objects.filter(
            school=student.school, is_published=True,
        ).filter(
            models_q_student_audience()
        ).order_by("-created_at")[:20]

        notifications = Notification.objects.filter(
            recipient=self.request.user
        ).order_by("-created_at")[:50]

        context.update({
            "student": student,
            "announcements": announcements,
            "notifications": notifications,
        })
        return context


def models_q_student_audience():
    from django.db.models import Count, Q

    return Q(audience=Announcement.Audience.ALL) | Q(audience=Announcement.Audience.STUDENTS)


class StudentMarkNotificationReadView(StudentRequiredMixin, View):
    def post(self, request, notification_id):
        notification = get_object_or_404(
            Notification, pk=notification_id, recipient=request.user
        )
        mark_notification_read(notification=notification)
        return redirect("dashboard:student_communication")


class NotificationOpenView(LoginRequiredMixin, View):
    def get(self, request, notification_id):
        notification = get_object_or_404(Notification, pk=notification_id, recipient=request.user)
        mark_notification_read(notification=notification)
        if notification.related_model == "LeaveRequest":
            if request.user.role == User.Role.TEACHER:
                return redirect("dashboard:my_leave_requests")
            if request.user.role in {User.Role.MANAGER, User.Role.PRINCIPAL}:
                return redirect("dashboard:staff_admin_leave_requests")
        if notification.related_model == "Quiz" and notification.related_object_id:
            if request.user.role == User.Role.TEACHER:
                return redirect("dashboard:teacher_quiz_attempts", quiz_id=notification.related_object_id)
            if request.user.role == User.Role.STUDENT:
                return redirect("dashboard:student_quiz_attempt", quiz_id=notification.related_object_id)
        if notification.related_model == "Assignment" and notification.related_object_id:
            if request.user.role == User.Role.TEACHER:
                return redirect("dashboard:teacher_assignment_submissions", assignment_id=notification.related_object_id)
        return redirect(get_dashboard_url_for_role(request.user))


class NotificationFeedView(LoginRequiredMixin, View):
    def get(self, request):
        from .context_processors import dashboard_notifications

        context = dashboard_notifications(request)
        return JsonResponse({
            "unread_count": context["unread_notification_count"],
            "notifications": [
                {"id": row.pk, "title": row.title, "message": row.message, "is_read": row.is_read}
                for row in context["dashboard_notifications"]
            ],
        })



class ParentRequiredMixin(RoleRequiredMixin):
    allowed_roles = [User.Role.PARENT]
    active_nav = None  # set per-view; drives sidebar active-link highlighting

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active"] = self.active_nav
        return context

    def get_children(self, request):
        return get_children_for_guardian(guardian_user=request.user)

    def get_child_or_404(self, request, student_id):
        """The ownership check that matters: a parent may only view a
        child actually linked to their own Guardian record."""
        children = self.get_children(request)
        return get_object_or_404(children, pk=student_id)


class ParentDashboardView(ParentRequiredMixin, TemplateView):
    """Overview landing page — one row per child (spec §18 'Parent ->
    Child 1/2/3'), each with a quick academic/finance snapshot and a link
    into that child's detail pages."""

    template_name = "dashboard/parent/overview.html"
    active_nav = "overview"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        children = self.get_children(self.request)

        child_rows = []
        for child in children:
            term = Term.objects.filter(
                academic_year__school=child.school, is_current=True
            ).first()
            average = None
            if term is not None:
                class_subjects = ClassSubject.objects.filter(
                    enrollments__student=child, enrollments__academic_year=term.academic_year
                ).distinct()
                totals = []
                for cs in class_subjects:
                    summary = compute_weighted_average(child, cs, term)
                    if summary["weight_covered"] > 0:
                        totals.append(summary["weighted_total"])
                if totals:
                    average = sum(totals) / len(totals)
            account_summary = compute_student_account_summary(student=child)
            child_rows.append({
                "student": child, "current_term": term, "average": average,
                "account_summary": account_summary,
            })

        unread_notifications = 0  # Provided by context processor as unread_notification_count

        context.update({
            "child_rows": child_rows,
            "unread_notifications": unread_notifications,
        })
        return context


class ParentChildAcademicView(ParentRequiredMixin, TemplateView):
    """Spec §18: academic performance, report books, attendance,
    assignments — for one specific child."""

    template_name = "dashboard/parent/child_academic.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        child = self.get_child_or_404(self.request, kwargs["student_id"])
        term = Term.objects.filter(
            academic_year__school=child.school, is_current=True
        ).first()

        subject_rows = []
        assignment_rows = []
        if term is not None:
            class_subjects = ClassSubject.objects.filter(
                enrollments__student=child, enrollments__academic_year=term.academic_year
            ).distinct().select_related("subject")
            grading_scheme = child.school.grading_schemes.filter(is_default=True).first()
            for cs in class_subjects:
                summary = compute_weighted_average(child, cs, term)
                completion = compute_student_subject_completion(
                    student=child, class_subject=cs, term=term
                )
                band = None
                if grading_scheme and summary["weight_covered"] > 0:
                    band = get_grade_for_mark(grading_scheme, summary["weighted_total"])
                subject_rows.append({
                    "subject": cs.subject.name,
                    "score": summary["weighted_total"],
                    "grade": band.grade if band else "-",
                    "is_complete": completion["is_complete"],
                })

            assignments = Assignment.objects.filter(
                class_subject__in=class_subjects, is_published=True,
            ).select_related("class_subject__subject")
            my_submissions = {
                s.assignment_id: s
                for s in AssignmentSubmission.objects.filter(student=child)
            }
            assignment_rows = [
                {"assignment": a, "submission": my_submissions.get(a.pk)} for a in assignments
            ]

        report_cards = ReportCard.objects.filter(student=child).select_related("term")

        context.update({
            "student": child,
            "current_term": term,
            "subject_rows": subject_rows,
            "assignment_rows": assignment_rows,
            "report_cards": report_cards,
            "academic_history": build_parent_academic_history(student=child),
        })
        return context


class ParentChildFinanceView(ParentRequiredMixin, TemplateView):
    """Spec §18: fees, payments, balances — for one specific child.
    Same 'own child's data' reasoning as the Student Finance page
    (Phase 16): this is showing a guardian their own dependent's
    billing, not a cross-account leak."""

    template_name = "dashboard/parent/child_finance.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        child = self.get_child_or_404(self.request, kwargs["student_id"])

        from django.db.models import Count, Q

        guardian = get_object_or_404(Guardian, user=self.request.user)
        invoices = Invoice.objects.filter(student=child).order_by("-issue_date")
        payments = get_student_payment_records(student=child)
        account_summary = compute_student_account_summary(student=child)
        financial_history = build_student_financial_history(student=child)
        family_summary = compute_family_account_summary(guardian=guardian)
        fee_structures = FeeStructure.objects.filter(school=child.school, academic_year__is_current=True, is_active=True).filter(Q(class_groups=child.current_class) | Q(class_group=child.current_class)).prefetch_related("items__category", "transport_options").distinct()

        context.update({
            "student": child,
            "invoices": invoices,
            "payments": payments,
            "account_summary": account_summary,
            "family_summary": family_summary,
            "fee_structures": fee_structures,
            "financial_history": financial_history,
        })
        return context


class ParentFeeStructurePDFView(ParentRequiredMixin, View):
    def get(self, request, student_id, structure_id):
        child = self.get_child_or_404(request, student_id)
        structure = get_object_or_404(FeeStructure, pk=structure_id, school=child.school, is_active=True)
        if not (structure.class_group_id == child.current_class_id or structure.class_groups.filter(pk=child.current_class_id).exists()):
            raise Http404("Fee structure not found.")
        from .services import generate_fee_structure_pdf
        pdf = generate_fee_structure_pdf(structure=structure, student=child, generated_by=request.user, request=request)
        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="fee_structure_{structure.academic_year.name}_{child.admission_number}.pdf"'
        return response


class ParentCommunicationView(ParentRequiredMixin, TemplateView):
    """Spec §18: announcements, and (spec §22) parent-facing
    notifications like 'Your child's Term 2 report is available.'
    Not scoped to a single child — a parent's notification inbox and the
    school's PARENTS-audience announcements are shared across all their
    children."""

    template_name = "dashboard/parent/communication.html"
    active_nav = "communication"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        children = self.get_children(self.request)
        schools = {child.school_id for child in children}

        announcements = Announcement.objects.filter(
            school_id__in=schools, is_published=True,
        ).filter(
            _parent_audience_q()
        ).order_by("-created_at")[:20]

        notifications = Notification.objects.filter(
            recipient=self.request.user
        ).order_by("-created_at")[:50]

        context.update({
            "children": children,
            "announcements": announcements,
            "notifications": notifications,
        })
        return context


def _parent_audience_q():
    from django.db.models import Count, Q
    return Q(audience=Announcement.Audience.ALL) | Q(audience=Announcement.Audience.PARENTS)


class ParentMarkNotificationReadView(ParentRequiredMixin, View):
    def post(self, request, notification_id):
        notification = get_object_or_404(
            Notification, pk=notification_id, recipient=request.user
        )
        mark_notification_read(notification=notification)
        return redirect("dashboard:parent_communication")



class TeacherRequiredMixin(RoleRequiredMixin):
    allowed_roles = [User.Role.TEACHER]
    active_nav = None  # set per-view; drives sidebar active-link highlighting

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active"] = self.active_nav
        return context

    def get_staff(self, request) -> Staff:
        return get_object_or_404(Staff, user=request.user)

    def get_my_class_subjects(self, staff):
        return ClassSubject.objects.filter(
            teaching_assignments__teacher=staff, teaching_assignments__is_active=True,
        ).distinct().select_related("subject", "class_group")

    def get_owned_class_subject_or_404(self, staff, class_subject_id):
        return get_object_or_404(self.get_my_class_subjects(staff), pk=class_subject_id)


class TeacherDashboardView(TeacherRequiredMixin, TemplateView):
    """Overview landing page — spec §9's category list condensed into
    stat cards linking to the detail pages below."""

    template_name = "dashboard/teacher/overview.html"
    active_nav = "overview"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        staff = self.get_staff(self.request)
        class_subjects = self.get_my_class_subjects(staff)

        pending_grading = AssignmentSubmission.objects.filter(
            assignment__class_subject__in=class_subjects,
            status=AssignmentSubmission.Status.SUBMITTED,
        ).count()

        from django.utils import timezone

        from .models import TimetableSlot as TimetableSlotModel

        weekday_map = {
            0: TimetableSlotModel.DayOfWeek.MONDAY, 1: TimetableSlotModel.DayOfWeek.TUESDAY,
            2: TimetableSlotModel.DayOfWeek.WEDNESDAY, 3: TimetableSlotModel.DayOfWeek.THURSDAY,
            4: TimetableSlotModel.DayOfWeek.FRIDAY, 5: TimetableSlotModel.DayOfWeek.SATURDAY,
        }
        today_code = weekday_map.get(timezone.localtime(timezone.now()).weekday())
        today_slots = TimetableSlot.objects.filter(
            teacher=staff, day_of_week=today_code
        ).select_related("period", "class_group", "room").order_by("period__order") if today_code else TimetableSlot.objects.none()

        unread_notifications = 0  # Provided by context processor as unread_notification_count

        context.update({
            "staff": staff,
            "class_subject_count": class_subjects.count(),
            "pending_grading": pending_grading,
            "today_slots": today_slots,
            "unread_notifications": unread_notifications,
        })
        return context


class TeacherClassesView(TeacherRequiredMixin, TemplateView):
    """Spec §9 'My classes', 'My subjects', 'My students'."""

    template_name = "dashboard/teacher/classes.html"
    active_nav = "classes"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        staff = self.get_staff(self.request)
        class_subjects = self.get_my_class_subjects(staff)

        from django.db.models import Count, Q

        class_subjects = class_subjects.annotate(
            student_count=Count(
                "enrollments",
                filter=Q(enrollments__status=Enrollment.Status.ENROLLED),
                distinct=True,
            )
        )
        rows = [
            {"class_subject": cs, "student_count": cs.student_count}
            for cs in class_subjects
        ]

        context.update({"staff": staff, "rows": rows})
        return context


class TeacherClassRosterView(TeacherRequiredMixin, TemplateView):
    """Spec §9 'My students' — the enrolled roster for one owned class+subject."""

    template_name = "dashboard/teacher/roster.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        staff = self.get_staff(self.request)
        class_subject = self.get_owned_class_subject_or_404(staff, kwargs["class_subject_id"])

        students = Student.objects.filter(
            enrollments__class_subject=class_subject
        ).distinct().order_by("admission_number")

        context.update({"class_subject": class_subject, "students": students})
        return context


def _timetable_period_display_name(name):
    """Hide generated weekday suffixes; weekdays already label the columns."""
    return re.sub(r"\s+\((?:MON|TUE|WED|THU|FRI)(?:/(?:MON|TUE|WED|THU|FRI))*\)$", "", name)


def _merged_weekly_break_label(cells):
    """Return one label only when a break/lunch fills every weekday cell."""
    if not cells:
        return ""
    labels = []
    for cell in cells:
        if cell.get("slot") or cell.get("slots"):
            return ""
        activities = cell.get("activities")
        label = cell.get("activity") or (activities[0] if activities and len(activities) == 1 else "")
        if not label:
            return ""
        labels.append(label)
    if len(set(labels)) == 1 and labels[0].casefold().startswith(("break", "lunch")):
        return labels[0]
    return ""


class TeacherTimetableView(TeacherRequiredMixin, TemplateView):
    """Spec §9 'My timetable'."""

    template_name = "dashboard/teacher/timetable.html"
    active_nav = "timetable"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        staff = self.get_staff(self.request)
        current_term = Term.objects.filter(
            academic_year__school=staff.school, academic_year__is_current=True, is_current=True,
        ).first()
        if current_term is None:
            current_term = Term.objects.filter(
                teaching_assignments__teacher=staff,
            ).select_related("academic_year").order_by("-academic_year__start_date", "-term_number").first()
        slots = TimetableSlot.objects.filter(teacher=staff)
        if current_term:
            slots = slots.filter(term=current_term)
        slots = slots.select_related(
            "period", "class_group__curriculum", "room",
            "class_subject__subject",
        ).order_by("day_of_week", "period__order")
        days = list(TimetableSlot.DayOfWeek.choices)
        periods = list(Period.objects.filter(school=staff.school).order_by("start_time", "end_time", "order"))
        periods_by_interval = {}
        for period in periods:
            periods_by_interval.setdefault((period.start_time, period.end_time), []).append(period)
        slots_by_period_day = {}
        for slot in slots:
            slots_by_period_day.setdefault((slot.period_id, slot.day_of_week), []).append(slot)
        schedule_rows = []
        for (start_time, end_time), interval_periods in periods_by_interval.items():
            names = list(dict.fromkeys(_timetable_period_display_name(period.name) for period in interval_periods))
            cells = []
            for day_code, _ in days:
                day_slots = [
                    slot
                    for period in interval_periods
                    for slot in slots_by_period_day.get((period.pk, day_code), [])
                ]
                activities = list(dict.fromkeys(
                    _timetable_period_display_name(period.name)
                    for period in interval_periods
                    if period.is_break and (not period.days_of_week or day_code in period.days_of_week)
                ))
                cells.append({
                    "day": day_code,
                    "slot": day_slots[0] if day_slots else None,
                    "activities": activities if not day_slots else [],
                })
            schedule_rows.append({
                "name": " / ".join(names),
                "start_time": start_time,
                "end_time": end_time,
                "is_activity": all(period.is_break for period in interval_periods),
                "merged_break_label": _merged_weekly_break_label(cells),
                "cells": cells,
            })
        context.update({
            "school": staff.school, "staff": staff, "slots": slots,
            "days": days, "periods": periods,
            "schedule_rows": schedule_rows, "schedule_term": current_term,
        })
        return context


class TeacherTimetablePDFView(TeacherTimetableView):
    def get(self, request, *args, **kwargs):
        context = self.get_context_data()
        staff = context["staff"]
        term = context.get("schedule_term")
        term_label = term.name if term else "weekly"
        return _timetable_pdf_response(
            request, context=context,
            filename=f"timetable_{staff.staff_id}_{term_label}",
            title=f"Teacher Timetable — {staff.user.get_full_name() or staff.user.username}",
            timetable_kind="teacher",
        )


class TeacherAttendanceView(TeacherRequiredMixin, TemplateView):
    """Spec §9/§11 'Record attendance' — the teacher's initial marking
    view for one owned class+subject on a given date (defaults today)."""

    template_name = "dashboard/teacher/attendance.html"

    def get_context_data(self, **kwargs):
        from django.utils import timezone

        context = super().get_context_data(**kwargs)
        staff = self.get_staff(self.request)
        class_subject = self.get_owned_class_subject_or_404(staff, kwargs["class_subject_id"])
        date_str = self.request.GET.get("date")
        target_date = (
            datetime.date.fromisoformat(date_str) if date_str
            else timezone.localtime(timezone.now()).date()
        )

        students = Student.objects.filter(
            enrollments__class_subject=class_subject
        ).distinct().order_by("admission_number")

        existing = {}
        session = AttendanceSession.objects.filter(
            class_subject=class_subject, date=target_date
        ).first()
        if session:
            existing = {r.student_id: r for r in session.records.all()}

        student_rows = [
            {"student": s, "record": existing.get(s.pk)} for s in students
        ]

        context.update({
            "class_subject": class_subject, "students": students,
            "target_date": target_date, "existing": existing,
            "student_rows": student_rows,
            "session_locked": session.is_locked if session else False,
            "status_choices": AttendanceRecord.Status.choices,
        })
        return context

    def post(self, request, class_subject_id):
        staff = self.get_staff(request)
        class_subject = self.get_owned_class_subject_or_404(staff, class_subject_id)
        target_date = datetime.date.fromisoformat(request.POST.get("date"))

        term = TeachingAssignment.objects.filter(
            teacher=staff, class_subject=class_subject, is_active=True
        ).select_related("term").first()
        term = term.term if term else None

        records = {}
        for student in Student.objects.filter(enrollments__class_subject=class_subject).distinct():
            status = request.POST.get(f"status_{student.pk}")
            if status:
                records[student.pk] = {
                    "status": status, "notes": request.POST.get(f"notes_{student.pk}", ""),
                }

        try:
            mark_attendance(
                class_subject=class_subject, term=term, date=target_date,
                taken_by=staff, records=records, request=request,
            )
        except ValueError as exc:
            return HttpResponseForbidden(str(exc))

        return redirect(
            f"{reverse('dashboard:teacher_attendance', args=[class_subject.pk])}?date={target_date}"
        )


class TeacherAssignmentsView(TeacherRequiredMixin, TemplateView):
    """Spec §9 'Assignments' — list across all owned classes, plus the
    create form ('Create assignment', 'Set instructions', 'Set deadline',
    'Define marks', 'Define submission format')."""

    template_name = "dashboard/teacher/assignments.html"
    active_nav = "assignments"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        staff = self.get_staff(self.request)
        class_subjects = self.get_my_class_subjects(staff)
        assignments = Assignment.objects.filter(
            class_subject__in=class_subjects
        ).select_related("class_subject__subject").order_by("-deadline")

        context.update({
            "class_subjects": class_subjects, "assignments": assignments,
            "submission_formats": Assignment.SubmissionFormat.choices,
        })
        return context

    def post(self, request):
        staff = self.get_staff(request)
        if request.POST.get("action") in {"reopen", "close"}:
            assignment = get_object_or_404(
                Assignment, pk=request.POST.get("assignment_id"),
                class_subject__in=self.get_my_class_subjects(staff),
            )
            assignment.overdue_reopened = request.POST.get("action") == "reopen"
            assignment.save(update_fields=["overdue_reopened", "updated_at"])
            return redirect("dashboard:teacher_assignments")
        class_subject = self.get_owned_class_subject_or_404(
            staff, request.POST.get("class_subject_id")
        )
        term_id = TeachingAssignment.objects.filter(
            teacher=staff, class_subject=class_subject, is_active=True
        ).values_list("term_id", flat=True).first()

        assignment = Assignment.objects.create(
            class_subject=class_subject, term_id=term_id,
            title=request.POST.get("title", ""),
            instructions=request.POST.get("instructions", ""),
            deadline=request.POST.get("deadline"),
            max_marks=request.POST.get("max_marks") or Decimal("100"),
            max_attempts=max(1, int(request.POST.get("max_attempts") or 1)),
            submission_format=request.POST.get("submission_format", Assignment.SubmissionFormat.FILE_UPLOAD),
            allow_resubmission=bool(request.POST.get("allow_resubmission")) or int(request.POST.get("max_attempts") or 1) > 1,
            created_by=staff,
        )
        question_file = request.FILES.get("question_file")
        if question_file:
            try:
                validate_upload(question_file, validate_course_material_content, 5)
            except (FileValidationError, ValidationError) as exc:
                assignment.delete()
                return HttpResponseForbidden(str(exc))
            AssignmentResource.objects.create(
                assignment=assignment, title=f"{assignment.title} questions", file=question_file,
            )
        for student in Student.objects.filter(enrollments__class_subject=class_subject).select_related("user").distinct():
            send_notification(
                recipient=student.user,
                notification_type=Notification.NotificationType.TASK_ADDED,
                title="New assignment added",
                body=f"{assignment.title} has been added for {class_subject.subject.name}.",
                related_model="Assignment", related_object_id=assignment.pk, request=request,
            )
        return redirect("dashboard:teacher_assignments")


class TeacherAssignmentSubmissionsView(TeacherRequiredMixin, View):
    """Spec §9 'Mark assignments', 'Provide feedback' — reuses
    services.grade_assignment_submission() (Phase 11), already tested."""

    template_name = "dashboard/teacher/submissions.html"

    def _get_owned_assignment(self, request, assignment_id):
        staff = self.get_staff(request)
        return get_object_or_404(
            Assignment, pk=assignment_id, class_subject__in=self.get_my_class_subjects(staff)
        )

    def get(self, request, assignment_id):
        assignment = self._get_owned_assignment(request, assignment_id)
        submissions = assignment.submissions.select_related("student").order_by("-submitted_at")
        return render(request, self.template_name, {
            "assignment": assignment, "submissions": submissions,
        })

    def post(self, request, assignment_id):
        from .services import grade_assignment_submission

        assignment = self._get_owned_assignment(request, assignment_id)
        staff = self.get_staff(request)
        submission = get_object_or_404(
            assignment.submissions, pk=request.POST.get("submission_id")
        )
        try:
            grade_assignment_submission(
                submission=submission,
                marks_obtained=Decimal(request.POST.get("marks_obtained")),
                feedback=request.POST.get("feedback", ""),
                graded_by=staff, request=request,
            )
        except ValueError as exc:
            return HttpResponseForbidden(str(exc))
        return redirect("dashboard:teacher_assignment_submissions", assignment_id=assignment.pk)


class TeacherMaterialsView(TeacherRequiredMixin, TemplateView):
    """Spec §9/§10 'Upload learning materials', 'Upload PDFs', 'Upload videos'."""

    template_name = "dashboard/teacher/materials.html"
    active_nav = "materials"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        staff = self.get_staff(self.request)
        class_subjects = self.get_my_class_subjects(staff)
        materials = CourseMaterial.objects.filter(
            class_subject__in=class_subjects
        ).select_related("class_subject__subject").order_by("-created_at")

        context.update({
            "class_subjects": class_subjects, "materials": materials,
            "material_types": CourseMaterial.MaterialType.choices,
        })
        return context

    def post(self, request):
        staff = self.get_staff(request)
        class_subject = self.get_owned_class_subject_or_404(
            staff, request.POST.get("class_subject_id")
        )
        term_id = TeachingAssignment.objects.filter(
            teacher=staff, class_subject=class_subject, is_active=True
        ).values_list("term_id", flat=True).first()

        material_type = request.POST.get("material_type")
        uploaded_file = request.FILES.get("file")
        if uploaded_file:
            category = COURSE_MATERIAL_TYPE_TO_CATEGORY.get(material_type)
            if category is None:
                return HttpResponseForbidden(
                    f"'{material_type}' does not accept a file upload; use "
                    f"external_url or text_content instead."
                )
            try:
                content_validator = {
                    "PDF": validate_pdf_content,
                    "IMAGE": validate_image_content,
                    "DOCUMENT": validate_course_material_content,
                    "VIDEO": validate_course_material_content,
                    "PRESENTATION": validate_course_material_content,
                }.get(material_type, validate_course_material_content)
                validate_upload(uploaded_file, content_validator, 5)
            except (FileValidationError, ValidationError) as exc:
                return HttpResponseForbidden(str(exc))

        CourseMaterial.objects.create(
            class_subject=class_subject, term_id=term_id,
            material_type=material_type,
            title=request.POST.get("title", ""),
            description=request.POST.get("description", ""),
            file=uploaded_file,
            external_url=request.POST.get("external_url", ""),
            text_content=request.POST.get("text_content", ""),
            uploaded_by=staff,
        )
        return redirect("dashboard:teacher_materials")


class TeacherAnnouncementsView(TeacherRequiredMixin, TemplateView):
    """Spec §9 'Publish course announcements' — this is Discussion
    (course-scoped, Phase 11), distinct from the school-wide Announcement
    model (Phase 15). See Phase 11's design note on that split."""

    template_name = "dashboard/teacher/announcements.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        staff = self.get_staff(self.request)
        class_subject = self.get_owned_class_subject_or_404(staff, kwargs["class_subject_id"])
        discussions = Discussion.objects.filter(
            class_subject=class_subject
        ).order_by("-is_pinned", "-created_at")

        context.update({"class_subject": class_subject, "discussions": discussions})
        return context

    def post(self, request, class_subject_id):
        staff = self.get_staff(request)
        class_subject = self.get_owned_class_subject_or_404(staff, class_subject_id)
        term_id = TeachingAssignment.objects.filter(
            teacher=staff, class_subject=class_subject, is_active=True
        ).values_list("term_id", flat=True).first()

        Discussion.objects.create(
            class_subject=class_subject, term_id=term_id,
            thread_type=Discussion.ThreadType.ANNOUNCEMENT,
            title=request.POST.get("title", ""), body=request.POST.get("body", ""),
            created_by=request.user,
        )
        return redirect("dashboard:teacher_announcements", class_subject_id=class_subject.pk)


class TeacherAssessmentsView(TeacherRequiredMixin, TemplateView):
    """Spec §9/§12 'Create assessments', 'Create exams'. Creates an
    Assessment against an AssessmentComponent that Academic Admin has
    already configured (Phase 7) — teachers don't define weighting
    schemes, only schedule instances of them."""

    template_name = "dashboard/teacher/assessments.html"
    active_nav = "assessments"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        staff = self.get_staff(self.request)
        class_subjects = self.get_my_class_subjects(staff)
        assessments = Assessment.objects.filter(
            class_subject__in=class_subjects
        ).select_related("class_subject__subject", "component").order_by("-created_at")

        quizzes = Quiz.objects.filter(class_subject__in=class_subjects).select_related(
            "class_subject__subject"
        ).order_by("-created_at")
        components = AssessmentComponent.objects.filter(
            structure__school=staff.school, structure__is_active=True,
            structure__term__teaching_assignments__teacher=staff,
            structure__term__teaching_assignments__is_active=True,
        ).select_related("assessment_type", "structure").distinct()
        context.update({
            "class_subjects": class_subjects, "assessments": assessments,
            "quizzes": quizzes, "components": components,
            "question_types": QuizQuestion.QuestionType.choices,
            "task_categories": Quiz.TaskCategory.choices,
            "quiz_submission_formats": Quiz.SubmissionFormat.choices,
        })
        return context

    def post(self, request):
        staff = self.get_staff(request)
        if request.POST.get("action") in {"reopen", "close"}:
            quiz = get_object_or_404(Quiz, pk=request.POST.get("quiz_id"), class_subject__in=self.get_my_class_subjects(staff))
            quiz.overdue_reopened = request.POST.get("action") == "reopen"
            quiz.save(update_fields=["overdue_reopened", "updated_at"])
            return redirect("dashboard:teacher_assessments")
        return HttpResponseForbidden("Teachers do not create assessments. The principal configures assessment structures.")


class TeacherMarkbookView(TeacherRequiredMixin, View):
    """Year-round, audited mark editing for classes the teacher taught."""
    template_name = "dashboard/teacher/markbook.html"
    active_nav = "assessments"

    def get_assessments(self, staff):
        return Assessment.objects.filter(
            class_subject__teaching_assignments__teacher=staff,
            class_subject__class_group__school=staff.school,
        ).select_related(
            "term__academic_year", "class_subject__class_group",
            "class_subject__subject", "component__assessment_type",
        ).distinct().order_by(
            "-term__academic_year__start_date", "-term__term_number", "title",
        )

    def build_context(self, request, staff, assessment=None, error=None, submitted=None):
        assessments = self.get_assessments(staff)
        students, existing_marks, student_rows = [], {}, []
        if assessment:
            students = list(Student.objects.filter(
                Q(enrollments__class_subject=assessment.class_subject,
                  enrollments__academic_year=assessment.term.academic_year)
                | Q(assessment_marks__assessment=assessment),
                school=staff.school,
            ).select_related("user").distinct().order_by("admission_number"))
            existing_marks = {
                mark.student_id: mark
                for mark in AssessmentMark.objects.filter(assessment=assessment)
            }
            student_rows = [{
                "student": student,
                "mark": existing_marks.get(student.pk),
                "value": (submitted.get(student.pk, "") if submitted is not None
                          else existing_marks.get(student.pk).marks_obtained
                          if existing_marks.get(student.pk) else ""),
            } for student in students]
        return {
            "active": self.active_nav, "assessments": assessments,
            "selected_assessment": assessment, "student_rows": student_rows,
            "error": error,
        }

    def get(self, request):
        staff = self.get_staff(request)
        assessment = None
        assessment_id = request.GET.get("assessment")
        if assessment_id:
            assessment = get_object_or_404(self.get_assessments(staff), pk=assessment_id)
        return render(request, self.template_name, self.build_context(request, staff, assessment))

    def post(self, request):
        staff = self.get_staff(request)
        assessment = get_object_or_404(
            self.get_assessments(staff), pk=request.POST.get("assessment_id"),
        )
        marks, submitted = {}, {}
        try:
            for key, raw in request.POST.items():
                if not key.startswith("mark_"):
                    continue
                student_id = int(key.removeprefix("mark_"))
                submitted[student_id] = raw
                if raw.strip():
                    marks[student_id] = Decimal(raw)
            record_teacher_markbook_marks(
                assessment=assessment, teacher=staff, marks=marks, request=request,
            )
        except (ValueError, ArithmeticError) as exc:
            return render(request, self.template_name,
                          self.build_context(request, staff, assessment, error=str(exc), submitted=submitted),
                          status=400)
        return redirect(f"{reverse('dashboard:teacher_markbook')}?assessment={assessment.pk}")


class TeacherQuizAttemptsView(TeacherRequiredMixin, View):
    template_name = "dashboard/teacher/quiz_attempts.html"

    def get_quiz(self, request, quiz_id):
        staff = self.get_staff(request)
        return get_object_or_404(Quiz, pk=quiz_id, class_subject__in=self.get_my_class_subjects(staff))

    def get(self, request, quiz_id):
        quiz = self.get_quiz(request, quiz_id)
        attempts = quiz.attempts.select_related("student__user").prefetch_related("answers__question")
        return render(request, self.template_name, {"quiz": quiz, "attempts": attempts})

    def post(self, request, quiz_id):
        quiz = self.get_quiz(request, quiz_id)
        answer = get_object_or_404(QuizAnswer, pk=request.POST.get("answer_id"), attempt__quiz=quiz)
        try:
            grade_quiz_short_answer(answer=answer, marks_awarded=Decimal(request.POST.get("marks_awarded")))
        except ValueError as exc:
            return HttpResponseForbidden(str(exc))
        return redirect("dashboard:teacher_quiz_attempts", quiz_id=quiz.pk)


class TeacherMarksEntryView(TeacherRequiredMixin, TemplateView):
    """Spec §9 'Enter marks'. Reuses services.record_assessment_marks()
    (this phase) for the write, and services.transition_assessment_workflow()
    (Phase 8) for the 'submit for review' action — which itself enforces
    'teachers cannot approve their own results' if this same teacher later
    tries to also approve it."""

    template_name = "dashboard/teacher/marks_entry.html"

    def _get_owned_assessment(self, request, assessment_id):
        staff = self.get_staff(request)
        return get_object_or_404(
            Assessment, pk=assessment_id, class_subject__in=self.get_my_class_subjects(staff)
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        assessment = self._get_owned_assessment(self.request, kwargs["assessment_id"])
        students = Student.objects.filter(
            enrollments__class_subject=assessment.class_subject
        ).distinct().order_by("admission_number")
        existing_marks = {
            m.student_id: m for m in AssessmentMark.objects.filter(assessment=assessment)
        }
        student_rows = [
            {"student": s, "mark": existing_marks.get(s.pk)} for s in students
        ]
        context.update({
            "assessment": assessment, "students": students, "existing_marks": existing_marks,
            "student_rows": student_rows,
        })
        return context

    def post(self, request, assessment_id):
        assessment = self._get_owned_assessment(request, assessment_id)
        staff = self.get_staff(request)

        if request.POST.get("action") == "submit_for_review":
            try:
                transition_assessment_workflow(
                    assessment=assessment, to_status=Assessment.WorkflowStatus.SUBMITTED,
                    actor=request.user, request=request,
                )
            except ValueError as exc:
                return HttpResponseForbidden(str(exc))
            return redirect("dashboard:teacher_assessments")

        marks = {}
        for student in Student.objects.filter(enrollments__class_subject=assessment.class_subject).distinct():
            raw = request.POST.get(f"mark_{student.pk}")
            if raw not in (None, ""):
                marks[student.pk] = Decimal(raw)

        try:
            record_assessment_marks(
                assessment=assessment, teacher=staff, marks=marks, request=request,
            )
        except ValueError as exc:
            return HttpResponseForbidden(str(exc))

        return redirect("dashboard:teacher_marks_entry", assessment_id=assessment.pk)


class TeacherCommunicationView(TeacherRequiredMixin, TemplateView):
    """Spec §9 'Announcements', 'Notifications' — the teacher's own inbox
    (school-wide/staff-audience Announcements + personal Notifications),
    distinct from course-level announcements they publish themselves
    (TeacherAnnouncementsView, above)."""

    template_name = "dashboard/teacher/communication.html"
    active_nav = "communication"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        staff = self.get_staff(self.request)

        announcements = Announcement.objects.filter(
            school=staff.school, is_published=True,
        ).filter(_teacher_audience_q()).order_by("-created_at")[:20]

        notifications = Notification.objects.filter(
            recipient=self.request.user
        ).order_by("-created_at")[:50]

        context.update({"announcements": announcements, "notifications": notifications})
        return context


def _teacher_audience_q():
    from django.db.models import Count, Q
    return (
        Q(audience=Announcement.Audience.ALL)
        | Q(audience=Announcement.Audience.TEACHERS)
        | Q(audience=Announcement.Audience.STAFF)
    )


class TeacherMarkNotificationReadView(TeacherRequiredMixin, View):
    def post(self, request, notification_id):
        notification = get_object_or_404(
            Notification, pk=notification_id, recipient=request.user
        )
        mark_notification_read(notification=notification)
        return redirect("dashboard:teacher_communication")



class FinanceRequiredMixin(RoleRequiredMixin):
    allowed_roles = [User.Role.MANAGER, User.Role.FINANCE_MANAGER]
    active_nav = None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active"] = self.active_nav
        return context

    def get_school(self, request):
        tenant_school = getattr(request, "school", None)
        if tenant_school is not None:
            return tenant_school
        try:
            return request.user.staff_profile.school
        except Exception:
            pass
        from django.core.cache import cache as _cache
        from .models import School
        cache_key = "finance:legacy_school_fallback"
        school = _cache.get(cache_key)
        if school is None:
            school = School.objects.filter(is_active=True).order_by("id").first()
            if school:
                _cache.set(cache_key, school, timeout=300)
        return school


class FinanceAdminDashboardView(FinanceRequiredMixin, TemplateView):
    """Overview — spec §19 stat cards: total billed/collected/outstanding,
    arrears, overdue invoices, recent payments. No academic data anywhere
    on this page."""

    template_name = "dashboard/finance/overview.html"
    active_nav = "finance_overview"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        summary = compute_school_financial_summary(school=school) if school else {}

        recent_payments = Payment.objects.filter(
            Q(invoice__school=school) | Q(family_guardian__school=school),
            status=Payment.Status.COMPLETED,
        ).select_related("invoice__student__user", "family_guardian").prefetch_related(
            "allocations__invoice__student__user", "receipt",
        ).distinct().order_by("-payment_date")[:10] if school else []

        pending_refunds = Refund.objects.filter(
            Q(payment__invoice__school=school) | Q(payment__family_guardian__school=school),
            status=Refund.Status.REQUESTED,
        ).count() if school else 0

        context.update({
            "school": school, "summary": summary,
            "recent_payments": recent_payments, "pending_refunds": pending_refunds,
        })
        return context


class FinanceAdminFeeStructuresView(FinanceRequiredMixin, TemplateView):
    template_name = "dashboard/finance/fee_structures.html"
    active_nav = "fee_structures"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        structures = (FeeStructure.objects.filter(school=school)
            .select_related("academic_year", "term", "class_group")
            .prefetch_related("items__category", "class_groups", "transport_options", "invoices")
            .order_by("-created_at") if school else FeeStructure.objects.none())
        edit_id = self.request.GET.get("edit")
        edit_structure = get_object_or_404(
            FeeStructure.objects.prefetch_related("items", "transport_options", "class_groups"),
            pk=edit_id, school=school,
        ) if edit_id else None
        context.update({
            "school": school, "structures": structures, "edit_structure": edit_structure,
            "academic_years": AcademicYear.objects.filter(school=school) if school else [],
            "terms": Term.objects.filter(academic_year__school=school) if school else [],
            "classes": Class.objects.filter(school=school, is_active=True).select_related("curriculum") if school else [],
            "categories": FeeCategory.objects.filter(school=school, is_active=True) if school else [],
            "default_particulars": ["Admission", "Student ID", "Tuition", "Meals", "Caution", "Activity fee", "Medical fee"],
            "default_optional_particulars": ["Coding and Robotics"],
        })
        return context

    def post(self, request):
        school = self.get_school(request)
        if request.POST.get("action") == "update_fee_structure":
            structure = get_object_or_404(FeeStructure, pk=request.POST.get("structure_id"), school=school)
            class_ids = request.POST.getlist("class_ids")
            classes = list(Class.objects.filter(pk__in=class_ids, school=school, is_active=True))
            if not classes:
                return HttpResponseForbidden("Select at least one class.")
            structure.name = request.POST.get("name", "").strip()
            structure.paybill_number = request.POST.get("paybill_number", "").strip()
            structure.account_number = request.POST.get("account_number", "").strip()
            structure.class_group = classes[0]
            structure.save(update_fields=["name", "paybill_number", "account_number", "class_group"])
            structure.class_groups.set(classes)
            for item_id, particulars, t1, t2, t3 in zip(
                request.POST.getlist("item_id"), request.POST.getlist("item_particulars"),
                request.POST.getlist("item_term_1"), request.POST.getlist("item_term_2"),
                request.POST.getlist("item_term_3"), strict=False,
            ):
                item = get_object_or_404(FeeStructureItem, pk=item_id, structure=structure)
                vals = [Decimal(t1 or "0"), Decimal(t2 or "0"), Decimal(t3 or "0")]
                item.particulars = particulars.strip()
                item.section = request.POST.get(f"item_section_{item_id}", FeeStructureItem.Section.TUITION)
                item.term_1_amount, item.term_2_amount, item.term_3_amount = vals
                item.amount = sum(vals)
                item.save(update_fields=["particulars", "section", "term_1_amount", "term_2_amount", "term_3_amount", "amount"])
            for route_id, route, one, two in zip(
                request.POST.getlist("route_id"), request.POST.getlist("edit_route_name"),
                request.POST.getlist("edit_one_way_amount"), request.POST.getlist("edit_two_way_amount"), strict=False,
            ):
                transport = get_object_or_404(FeeStructureTransport, pk=route_id, structure=structure)
                transport.route_name = route.strip()
                transport.one_way_amount = Decimal(one or "0")
                transport.two_way_amount = Decimal(two or "0")
                transport.save(update_fields=["route_name", "one_way_amount", "two_way_amount"])
            return redirect("dashboard:finance_fee_structures")
        academic_year = get_object_or_404(AcademicYear, pk=request.POST.get("academic_year_id"), school=school)
        class_ids = request.POST.getlist("class_ids") or ([request.POST.get("class_id")] if request.POST.get("class_id") else [])
        classes = list(Class.objects.filter(pk__in=class_ids, school=school, is_active=True))
        if not classes:
            return HttpResponseForbidden("Select at least one class.")
        category, _ = FeeCategory.objects.get_or_create(school=school, code="GENERAL", defaults={"name": "General fees"})
        try:
            legacy_term = get_object_or_404(Term, pk=request.POST.get("term_id"), academic_year=academic_year) if request.POST.get("term_id") else None
            structure = FeeStructure.objects.create(
                school=school, academic_year=academic_year, term=legacy_term, class_group=classes[0],
                name=request.POST.get("name", "").strip() or f"Fee Structure - {academic_year.name}",
                paybill_number=request.POST.get("paybill_number", "").strip(),
                account_number=request.POST.get("account_number", "").strip(),
            )
            structure.class_groups.set(classes)
            if request.POST.get("category_id") and request.POST.get("amount"):
                old_category = get_object_or_404(FeeCategory, pk=request.POST.get("category_id"), school=school, is_active=True)
                old_amount = Decimal(request.POST.get("amount"))
                FeeStructureItem.objects.create(structure=structure, category=old_category, particulars=old_category.name, amount=old_amount)
            for section, prefix in (
                (FeeStructureItem.Section.TUITION, ""),
                (FeeStructureItem.Section.OPTIONAL, "optional_"),
            ):
                rows = zip(
                    request.POST.getlist(f"{prefix}particulars"),
                    request.POST.getlist(f"{prefix}term_1_amount"),
                    request.POST.getlist(f"{prefix}term_2_amount"),
                    request.POST.getlist(f"{prefix}term_3_amount"), strict=False,
                )
                for particulars, t1, t2, t3 in rows:
                    particulars = particulars.strip()
                    if not particulars:
                        continue
                    vals = [Decimal(v or "0") for v in (t1, t2, t3)]
                    if not any(vals):
                        continue
                    code = ("P_" + "_".join(particulars.upper().split()))[:20]
                    row_category, _ = FeeCategory.objects.get_or_create(
                        school=school, code=code, defaults={"name": particulars}
                    )
                    FeeStructureItem.objects.create(
                        structure=structure, category=row_category, particulars=particulars,
                        section=section, amount=sum(vals), term_1_amount=vals[0],
                        term_2_amount=vals[1], term_3_amount=vals[2],
                        is_mandatory=(section == FeeStructureItem.Section.TUITION),
                    )
            for route, one, two in zip(request.POST.getlist("route_name"), request.POST.getlist("one_way_amount"), request.POST.getlist("two_way_amount"), strict=False):
                if route.strip() and (one or two):
                    FeeStructureTransport.objects.create(structure=structure, route_name=route.strip(), one_way_amount=Decimal(one or "0"), two_way_amount=Decimal(two or "0"))
            current_term = Term.objects.filter(
                academic_year=academic_year, is_current=True,
            ).first()
            if current_term and (legacy_term is None or legacy_term == current_term):
                for class_group in classes:
                    for student in Student.objects.filter(
                        school=school, current_class=class_group, is_active=True,
                    ).select_related("current_class"):
                        ensure_current_term_invoice_for_student(
                            student=student, issued_by=request.user, request=request,
                        )
            return redirect("dashboard:finance_fee_structures")
        except (ValueError, TypeError) as exc:
            return HttpResponseForbidden(str(exc))


class FinanceFeeStructurePDFView(FinanceRequiredMixin, View):
    def get(self, request, structure_id):
        structure = get_object_or_404(FeeStructure, pk=structure_id, school=self.get_school(request))
        from .services import generate_fee_structure_pdf
        pdf = generate_fee_structure_pdf(structure=structure, student=None, generated_by=request.user, request=request)
        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="fee_structure_{structure.academic_year.name}.pdf"'
        return response


class FinanceAdminInvoicesView(FinanceRequiredMixin, TemplateView):
    """Spec §19 'Invoices'. List + generate-invoice action, reusing
    services.generate_invoice_for_student() (Phase 12, already tested)."""

    template_name = "dashboard/finance/invoices.html"
    active_nav = "invoices"

    def get_context_data(self, **kwargs):
        from django.core.paginator import Paginator

        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        status_filter = self.request.GET.get("status", "")
        student_query = self.request.GET.get("student_q", "").strip()
        curriculum_id = self.request.GET.get("curriculum_id", "").strip()
        class_id = self.request.GET.get("class_id", "").strip()

        invoices = Invoice.objects.filter(school=school).select_related(
            "student__user", "academic_year", "term"
        ).order_by("-issue_date") if school else Invoice.objects.none()
        if status_filter:
            invoices = invoices.filter(status=status_filter)

        paginator = Paginator(invoices, 25)
        page_obj = paginator.get_page(self.request.GET.get("page"))

        students = Student.objects.filter(school=school, is_active=True).select_related(
            "user", "current_class", "current_class__curriculum",
        ).only(
            "id", "admission_number", "user__first_name", "user__last_name",
            "user__username", "current_class__name", "current_class__curriculum__name",
        ) if school else Student.objects.none()
        if curriculum_id:
            students = students.filter(current_class__curriculum_id=curriculum_id)
        if class_id:
            students = students.filter(current_class_id=class_id)
        if student_query:
            students = students.filter(
                Q(admission_number__icontains=student_query)
                | Q(user__first_name__icontains=student_query)
                | Q(user__last_name__icontains=student_query)
                | Q(user__username__icontains=student_query)
            )
        elif not curriculum_id and not class_id:
            # Avoid rendering every school student into a select on initial
            # page load. Search or choose a curriculum/class to narrow it.
            students = students.none()

        curricula = Curriculum.objects.filter(
            school=school, is_active=True,
        ).order_by("name") if school else Curriculum.objects.none()
        classes = Class.objects.filter(
            school=school, is_active=True,
        ).select_related("curriculum").order_by("curriculum__name", "level_order", "name") if school else Class.objects.none()
        if curriculum_id:
            classes = classes.filter(curriculum_id=curriculum_id)

        context.update({
            "school": school, "invoices": page_obj, "page_obj": page_obj,
            "status_choices": Invoice.Status.choices, "status_filter": status_filter,
            "fee_structures": FeeStructure.objects.filter(school=school, is_active=True) if school else [],
            "students": students.order_by("user__last_name", "user__first_name", "admission_number")[:500],
            "curricula": curricula, "classes": classes,
            "student_query": student_query, "curriculum_id": curriculum_id,
            "class_id": class_id,
        })
        return context

    def post(self, request):
        school = self.get_school(request)
        student = get_object_or_404(Student, pk=request.POST.get("student_id"), school=school)
        fee_structure = get_object_or_404(
            FeeStructure, pk=request.POST.get("fee_structure_id"), school=school
        )
        try:
            generate_invoice_for_student(
                student=student, fee_structure=fee_structure,
                academic_year=fee_structure.academic_year, term=fee_structure.term,
                issued_by=request.user, due_date=request.POST.get("due_date"),
                request=request,
            )
        except ValueError as exc:
            return HttpResponseForbidden(str(exc))
        return redirect("dashboard:finance_invoices")


class FinanceAdminInvoiceDetailView(FinanceRequiredMixin, View):
    """Spec §19 'Payments', 'Partial payments', 'Balances'. View one
    invoice + record a payment against it, reusing
    services.record_payment() (Phase 12, already tested)."""

    template_name = "dashboard/finance/invoice_detail.html"
    active_nav = "invoices"

    def get(self, request, invoice_id):
        school = self.get_school(request)
        invoice = get_object_or_404(
            Invoice.objects.select_related("student__user"), pk=invoice_id, school=school
        )
        return render(request, self.template_name, {
            "invoice": invoice, "active": self.active_nav,
            "payment_methods": [
                choice for choice in Payment.Method.choices
                if choice[0] in {
                    Payment.Method.CASH, Payment.Method.BANK_TRANSFER,
                    Payment.Method.MOBILE_MONEY, Payment.Method.MPESA,
                }
            ],
        })

    def post(self, request, invoice_id):
        school = self.get_school(request)
        invoice = get_object_or_404(Invoice, pk=invoice_id, school=school)
        try:
            record_payment(
                invoice=invoice, amount=Decimal(request.POST.get("amount")),
                payment_method=request.POST.get("payment_method"),
                payment_date=request.POST.get("payment_date"),
                received_by=request.user, payer_name=request.POST.get("payer_name", ""),
                gateway_reference=request.POST.get("gateway_reference", ""),
                request=request,
            )
        except ValueError as exc:
            return HttpResponseForbidden(str(exc))
        return redirect("dashboard:finance_invoice_detail", invoice_id=invoice.pk)


class FinanceAdminFamilyPaymentView(FinanceRequiredMixin, TemplateView):
    template_name = "dashboard/finance/family_payment.html"
    active_nav = "family_payments"

    def get_context_data(self, **kwargs):
        from django.core.paginator import Paginator

        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        families = []
        page_obj = None
        if school:
            guardian_qs = Guardian.objects.filter(
                school=school, is_active=True
            ).order_by("last_name", "first_name")
            # Family histories are intentionally paged in small chunks: each
            # family can have many invoices and years of payment allocations.
            paginator = Paginator(guardian_qs, 8)
            page_number = self.request.GET.get("page")
            page_obj = paginator.get_page(page_number)
            for guardian in page_obj:
                children = list(Student.objects.filter(
                    school=school, studentguardian__guardian=guardian
                ).distinct().select_related("user", "current_class"))
                summary = compute_family_account_summary(guardian=guardian, children=children)
                invoices = Invoice.objects.filter(
                    school=school, student__in=children
                ).exclude(status=Invoice.Status.CANCELLED).select_related(
                    "student__user"
                ).order_by("student_id", "issue_date")
                invoice_list = list(invoices)
                family_payments = list(Payment.objects.filter(
                    family_guardian=guardian, invoice__isnull=True,
                ).select_related("received_by").prefetch_related(
                    "allocations__invoice__student__user", "refunds",
                ).order_by("-payment_date"))
                for payment in family_payments:
                    payment.edit_allocation_rows = []
                    if (payment.status == Payment.Status.COMPLETED
                            and not payment.refunds.all()
                            and self.request.user.role in {
                                User.Role.MANAGER, User.Role.FINANCE_MANAGER,
                            }):
                        allocations_by_invoice = {
                            allocation.invoice_id: allocation.amount
                            for allocation in payment.allocations.all()
                        }
                        payment.edit_allocation_rows = [{
                            "invoice": invoice,
                            "amount": allocations_by_invoice.get(invoice.pk, ""),
                        } for invoice in invoice_list]
                families.append({
                    "guardian": guardian,
                    "children": children,
                    "child_balances": summary["children"],
                    "invoices": invoice_list,
                    "payments": family_payments,
                    "total_billed": summary["total_billed"],
                    "total_paid": summary["total_paid"],
                    "outstanding_balance": summary["outstanding_balance"],
                })
        context.update({
            "school": school,
            "families": families,
            "page_obj": page_obj,
            "payment_methods": [
                choice for choice in Payment.Method.choices
                if choice[0] in {
                    Payment.Method.CASH, Payment.Method.BANK_TRANSFER,
                    Payment.Method.MOBILE_MONEY, Payment.Method.MPESA,
                }
            ],
            "can_edit_family_payments": self.request.user.role in {
                User.Role.MANAGER, User.Role.FINANCE_MANAGER,
            },
        })
        return context

    def post(self, request):
        school = self.get_school(request)
        if request.POST.get("action") == "update_payment":
            if request.user.role not in {
                User.Role.MANAGER, User.Role.FINANCE_MANAGER,
            }:
                return HttpResponseForbidden("Only the manager or finance officer can edit family payments.")
            guardian = get_object_or_404(
                Guardian, pk=request.POST.get("guardian_id"), school=school,
            )
            payment = get_object_or_404(
                Payment, pk=request.POST.get("payment_id"), family_guardian=guardian,
                invoice__isnull=True,
            )
            allocations = []
            try:
                for invoice_id in request.POST.getlist("invoice_id"):
                    raw_amount = request.POST.get(f"edit_allocation_{invoice_id}", "").strip()
                    if not raw_amount or Decimal(raw_amount) == 0:
                        continue
                    invoice = get_object_or_404(
                        Invoice, pk=invoice_id, school=school,
                        student__studentguardian__guardian=guardian,
                    )
                    allocations.append((invoice, Decimal(raw_amount)))
                payment_date_value = datetime.datetime.fromisoformat(
                    request.POST.get("payment_date", "").strip()
                )
                if timezone.is_naive(payment_date_value):
                    payment_date_value = timezone.make_aware(payment_date_value)
                update_family_payment(
                    payment=payment, guardian=guardian,
                    amount=Decimal(request.POST.get("amount")), allocations=allocations,
                    payment_method=request.POST.get("payment_method"),
                    payment_date=payment_date_value, edited_by=request.user,
                    payer_name=request.POST.get("payer_name", ""),
                    reference=request.POST.get("reference", ""),
                    notes=request.POST.get("notes", ""), request=request,
                )
            except (ValueError, TypeError, InvalidOperation) as exc:
                return HttpResponseForbidden(str(exc))
            return redirect("dashboard:finance_family_payment")

        guardian = get_object_or_404(
            Guardian, pk=request.POST.get("guardian_id"), school=school, is_active=True
        )
        allocations = []
        for invoice_id in request.POST.getlist("invoice_id"):
            raw_amount = request.POST.get(f"allocation_{invoice_id}", "").strip()
            if not raw_amount:
                continue
            invoice = get_object_or_404(
                Invoice, pk=invoice_id, school=school, student__studentguardian__guardian=guardian
            )
            allocations.append((invoice, Decimal(raw_amount)))
        try:
            record_family_payment(
                guardian=guardian, amount=Decimal(request.POST.get("amount")),
                allocations=allocations,
                payment_method=request.POST.get("payment_method"),
                payment_date=request.POST.get("payment_date") or timezone.now(),
                received_by=request.user, payer_name=request.POST.get("payer_name", ""),
                reference=request.POST.get("reference", ""),
                notes=request.POST.get("notes", ""), request=request,
            )
        except (ValueError, TypeError) as exc:
            return HttpResponseForbidden(str(exc))
        return redirect("dashboard:finance_family_payment")


class FinanceAdminRefundsView(FinanceRequiredMixin, TemplateView):
    """Spec §19 'Refunds'. Approval queue, reusing
    services.decide_refund() (Phase 12, already tested — including the
    'cannot decide the same refund twice' guard)."""

    template_name = "dashboard/finance/refunds.html"
    active_nav = "refunds"

    def get_context_data(self, **kwargs):
        from django.core.paginator import Paginator

        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        refunds = Refund.objects.filter(
            Q(payment__invoice__school=school) | Q(payment__family_guardian__school=school)
        ).select_related(
            "payment__invoice__student__user", "payment__family_guardian",
        ).order_by("-requested_at") if school else Refund.objects.none()
        paginator = Paginator(refunds, 25)
        page_obj = paginator.get_page(self.request.GET.get("page"))
        context.update({"school": school, "refunds": page_obj, "page_obj": page_obj})
        return context

    def post(self, request):
        school = self.get_school(request)
        refund = get_object_or_404(
            Refund.objects.filter(
                Q(payment__invoice__school=school) | Q(payment__family_guardian__school=school)
            ), pk=request.POST.get("refund_id"),
        )
        approve = request.POST.get("action") == "approve"
        try:
            decide_refund(
                refund=refund, approve=approve, decided_by=request.user,
                refund_method=request.POST.get("refund_method", ""),
                reference_number=request.POST.get("reference_number", ""),
                request=request,
            )
        except ValueError as exc:
            return HttpResponseForbidden(str(exc))
        return redirect("dashboard:finance_refunds")



class StaffAdminRequiredMixin(RoleRequiredMixin):
    allowed_roles = [User.Role.SUPER_ADMIN, User.Role.MANAGER, User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL]
    active_nav = None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active"] = self.active_nav
        return context

    def get_school(self, request):
        if request.user.is_superuser or request.user.role == User.Role.SUPER_ADMIN:
            selected_id = request.session.get("selected_school_id") or request.POST.get("school_id") or request.GET.get("school_id")
            if selected_id:
                return School.objects.filter(pk=selected_id, is_active=True).first()
            schools = School.objects.filter(is_active=True)
            return schools.first() if schools.count() == 1 else None
        if getattr(request, "school", None) is not None:
            return request.school
        try:
            return request.user.staff_profile.school
        except Staff.DoesNotExist:
            schools = School.objects.filter(is_active=True)
            return schools.first() if schools.count() == 1 else None


class StaffAdminDashboardView(StaffAdminRequiredMixin, TemplateView):
    """Overview — staff counts by employment status, pending leave
    requests, today's attendance summary."""

    template_name = "dashboard/staff_admin/overview.html"
    active_nav = "staff_overview"
    allowed_roles = [User.Role.MANAGER, User.Role.DEPUTY_PRINCIPAL]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        staff_qs = Staff.objects.filter(school=school) if school else Staff.objects.none()
        if self.request.user.role == User.Role.DEPUTY_PRINCIPAL:
            staff_qs = staff_qs.filter(user__role=User.Role.TEACHER)

        context.update({
            "school": school,
            "total_staff": staff_qs.filter(is_active=True).count(),
            "on_leave_count": staff_qs.filter(
                employment_status=Staff.EmploymentStatus.ON_LEAVE
            ).count(),
            "pending_leave_requests": LeaveRequest.objects.filter(
                staff__school=school, staff__user__role=User.Role.TEACHER,
                status=LeaveRequest.Status.PENDING,
            ).count() if school else 0,
            "departments": Department.objects.filter(school=school, is_active=True) if school else [],
        })
        return context


class StaffAdminStaffListView(StaffAdminRequiredMixin, TemplateView):
    """Spec §6 'Staff profiles', 'Departments', 'Job titles', 'Employment
    status'. List + search; create-staff action is deliberately NOT a
    quick inline form here — creating a Staff record requires first
    creating its linked User (username/password/role), which is a
    distinct enough operation to warrant its own confirmation step rather
    than a silent side-effect of this list page. See StaffAdminStaffCreateView."""

    template_name = "dashboard/staff_admin/staff_list.html"
    active_nav = "staff"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        is_super_admin = self.request.user.is_superuser or self.request.user.role == User.Role.SUPER_ADMIN
        staff_qs = (Staff.objects.all() if is_super_admin and not school else Staff.objects.filter(school=school)).select_related(
            "user", "department", "school"
        ) if (school or is_super_admin) else Staff.objects.none()

        teacher_mode = self.request.GET.get("teachers") == "1" or self.request.user.role in {User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL}
        if teacher_mode:
            staff_qs = staff_qs.filter(user__role=User.Role.TEACHER)
        search = self.request.GET.get("q", "").strip()
        if search:
            staff_qs = staff_qs.filter(
                Q(staff_id__icontains=search) | Q(user__first_name__icontains=search)
                | Q(user__last_name__icontains=search) | Q(job_title__icontains=search)
            )

        department_id = self.request.GET.get("department", "").strip()
        if department_id.isdigit():
            staff_qs = staff_qs.filter(department_id=department_id)
        else:
            department_id = ""
        status_filter = self.request.GET.get("status", "").strip()
        if status_filter in Staff.EmploymentStatus.values:
            staff_qs = staff_qs.filter(employment_status=status_filter)
        else:
            status_filter = ""

        sort_by = self.request.GET.get("sort", "name")
        sort_options = {
            "name": "user__last_name", "staff_id": "staff_id", "job_title": "job_title",
            "department": "department__name", "date_hired": "date_hired",
        }
        if sort_by == "salary" and (
            self.request.user.is_superuser
            or self.request.user.role in {User.Role.SUPER_ADMIN, User.Role.MANAGER}
        ):
            sort_field = "salary"
        else:
            if sort_by not in sort_options:
                sort_by = "name"
            sort_field = sort_options[sort_by]
        direction = "-" if self.request.GET.get("direction") == "desc" else ""
        staff_qs = staff_qs.order_by(f"{direction}{sort_field}", "user__first_name", "staff_id")

        from django.core.paginator import Paginator
        page_size_raw = self.request.GET.get("page_size", "25")
        page_size = int(page_size_raw) if page_size_raw in {"25", "50", "200"} else 25
        paginator = Paginator(staff_qs, page_size)
        page_obj = paginator.get_page(self.request.GET.get("page"))
        grouped = {}
        for staff in page_obj.object_list:
            label = staff.department.name if staff.department_id else "No department"
            grouped.setdefault(label, []).append(staff)
        staff_groups = [{"department": label, "staff": rows} for label, rows in grouped.items()]
        can_view_salary = is_super_admin or self.request.user.role == User.Role.MANAGER
        context.update({
            "school": school, "staff_list": page_obj, "staff_groups": staff_groups,
            "page_obj": page_obj, "search": search, "page_size": page_size,
            "selected_department": department_id, "selected_status": status_filter,
            "sort_by": sort_by, "direction": self.request.GET.get("direction", "asc"),
            "can_view_salary": can_view_salary,
            "is_super_admin": is_super_admin,
            "departments": Department.objects.filter(is_active=True) if is_super_admin and not school else (Department.objects.filter(school=school, is_active=True) if school else []),
            "employment_statuses": Staff.EmploymentStatus.choices,
            "schools": School.objects.filter(is_active=True) if is_super_admin else [],
            "teacher_mode": teacher_mode,
            "active": "teachers" if teacher_mode else self.active_nav,
        })
        return context


class StaffAdminStaffCreateView(StaffAdminRequiredMixin, View):
    """Spec §6 'Create staff'. Creates the User (login) and Staff
    (HR profile) together — a Staff record cannot exist without a User,
    per the OneToOneField in Phase 3's model."""
    deputy_write_allowed = True

    def post(self, request):
        from django.utils.crypto import get_random_string

        is_super_admin = request.user.is_superuser or request.user.role == User.Role.SUPER_ADMIN
        school = (get_object_or_404(School, pk=request.POST.get("school_id"))
                  if is_super_admin and request.POST.get("school_id")
                  else self.get_school(request))
        if school is None:
            return HttpResponseForbidden("Select a school before enrolling a teacher.")
        first_name = request.POST.get("first_name", "").strip()
        last_name = request.POST.get("last_name", "").strip()
        staff_id = request.POST.get("staff_id", "").strip()
        job_title = request.POST.get("job_title", "").strip()
        if not first_name or not last_name or not staff_id or not job_title:
            return HttpResponseForbidden("First name, last name, Staff ID, and job title are required.")
        if len(staff_id) > 30 or len(job_title) > 150:
            return HttpResponseForbidden("Staff ID must be 30 characters or fewer and job title 150 characters or fewer.")
        username = request.POST.get("username", "").strip() or slugify(staff_id).replace("-", "_") or "teacher"
        if User.objects.filter(username=username).exists():
            return HttpResponseForbidden("That username already exists. Enter a unique username.")
        requested_role = User.Role.TEACHER

        temporary_password = request.POST.get("password") or get_random_string(16)
        department_id = request.POST.get("department_id") or None
        department = get_object_or_404(Department, pk=department_id, school=school) if department_id else None
        try:
            photo = validate_upload(request.FILES.get("photo"), validate_image_content, 5)
            hired_date = datetime.date.fromisoformat(request.POST.get("date_hired", "")) if request.POST.get("date_hired") else datetime.date.today()
            salary = Decimal(request.POST.get("salary") or "0") if is_super_admin or request.user.role == User.Role.MANAGER else Decimal("0")
            if salary < 0:
                raise ValueError("Salary cannot be negative.")
            with transaction.atomic():
                new_user = User.objects.create_user(
                    username=username, password=temporary_password,
                    first_name=first_name, last_name=last_name,
                    email=request.POST.get("email", "").strip(),
                    phone_number=request.POST.get("phone_number", "").strip(),
                    role=requested_role, must_change_password=True,
                )
                teacher_profile = Staff.objects.create(
                    user=new_user, school=school, staff_id=staff_id,
                    department=department, job_title=job_title,
                    date_hired=hired_date, salary=salary, photo=photo,
                    national_id=request.POST.get("national_id", "").strip(),
                    kra_pin=request.POST.get("kra_pin", "").strip(),
                )
        except (ValueError, TypeError, ValidationError, IntegrityError, InvalidOperation) as exc:
            return HttpResponseForbidden(str(exc) or "A teacher with that Staff ID already exists.")
        log_audit(
            actor=request.user, action=AuditLog.Action.CREATE, request=request,
            target_model="Staff", target_object_id=teacher_profile.pk,
            description=f"Created teacher profile {teacher_profile.staff_id} at {school.name}.",
        )
        if not request.POST.get("password"):
            messages.success(request, f"Temporary sign-in password for {username}: {temporary_password}")
        return redirect("dashboard:staff_admin_staff_list" + ("?teachers=1" if request.user.role != User.Role.MANAGER else ""))


class StaffAdminTeacherImportTemplateView(StaffAdminRequiredMixin, View):
    allowed_roles = [User.Role.SUPER_ADMIN, User.Role.MANAGER, User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL]

    def get(self, request):
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="teacher_import_template.csv"'
        writer = csv.writer(response)
        writer.writerow([
            "name", "staff_id", "job_title", "department", "email", "phone_number",
            "date_hired", "national_id", "kra_pin", "salary",
        ])
        writer.writerow([
            "Jane Wanjiku", "TCH001", "Mathematics Teacher", "Mathematics",
            "jane@example.com", "+254700000000", "2026-01-05", "12345678",
            "A001234567X", "65000.00",
        ])
        return response


class StaffAdminTeacherImportView(StaffAdminRequiredMixin, View):
    allowed_roles = [User.Role.SUPER_ADMIN, User.Role.MANAGER, User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL]
    deputy_write_allowed = True

    def _rows_from_upload(self, uploaded):
        filename = uploaded.name.lower()
        if not filename.endswith((".csv", ".xlsx", ".pdf")):
            raise ValueError("Upload a CSV, XLSX, or text-based PDF file.")
        if filename.endswith(".xlsx"):
            from openpyxl import load_workbook
            workbook = load_workbook(uploaded, read_only=True, data_only=True)
            values = list(workbook.active.values)
            if not values:
                return []
            headers = [str(value or "").strip().lower() for value in values[0]]
            return [dict(zip(headers, row, strict=False)) for row in values[1:] if any(row)]
        if filename.endswith(".pdf"):
            from pypdf import PdfReader
            lines = [line.strip() for line in "\n".join(
                page.extract_text() or "" for page in PdfReader(uploaded).pages
            ).splitlines() if line.strip()]
            if not lines:
                return []
            delimiter = "\t" if "\t" in lines[0] else ","
            headers = [part.strip().lower() for part in lines[0].split(delimiter)]
            return [dict(zip(headers, line.split(delimiter), strict=False)) for line in lines[1:]]
        uploaded.seek(0)
        return list(csv.DictReader(io.TextIOWrapper(uploaded, encoding="utf-8-sig")))

    def post(self, request):
        school = self.get_school(request)
        uploaded = request.FILES.get("teacher_file")
        if school is None or uploaded is None:
            return HttpResponseForbidden("Select a school and upload a CSV, XLSX, or text-based PDF file.")
        if uploaded.size > 10 * 1024 * 1024:
            return HttpResponseForbidden("Teacher import files must be 10 MB or smaller.")
        try:
            rows = self._rows_from_upload(uploaded)
            if not rows:
                raise ValueError("The uploaded document contains no teacher rows.")
            headers = {str(key).strip().lower() for key in rows[0]}
            required = {"name", "staff_id", "job_title"}
            missing = required - headers
            if missing:
                raise ValueError("Missing required columns: " + ", ".join(sorted(missing)))

            from django.utils.crypto import get_random_string
            from django.utils.text import slugify as make_slug

            created = updated = 0
            credential_rows = []
            seen_staff_ids = set()
            with transaction.atomic():
                for line_number, raw in enumerate(rows, start=2):
                    row = {
                        str(key).strip().lower(): str(value).strip() if value is not None else ""
                        for key, value in raw.items()
                    }
                    full_name = row.get("name", "").split()
                    staff_id = row.get("staff_id", "")
                    job_title = row.get("job_title", "")
                    if not full_name or not staff_id or not job_title:
                        raise ValueError(f"Row {line_number}: name, staff_id, and job_title are required.")
                    if len(staff_id) > 30 or len(job_title) > 150:
                        raise ValueError(f"Row {line_number}: staff_id must be 30 characters or fewer and job_title 150 characters or fewer.")
                    if staff_id in seen_staff_ids:
                        raise ValueError(f"Row {line_number}: duplicate Staff ID '{staff_id}' in this file.")
                    seen_staff_ids.add(staff_id)
                    first_name, last_name = full_name[0], " ".join(full_name[1:])
                    staff = Staff.objects.filter(school=school, staff_id=staff_id).select_related("user").first()
                    if staff and staff.user.role != User.Role.TEACHER:
                        raise ValueError(f"Row {line_number}: Staff ID {staff_id} belongs to a non-teacher account.")
                    department_name = row.get("department", "")
                    department = None
                    if department_name:
                        department = Department.objects.filter(
                            school=school, name__iexact=department_name, is_active=True,
                        ).first()
                        if department is None:
                            raise ValueError(f"Row {line_number}: department '{department_name}' was not found.")
                    hired_date = datetime.date.today()
                    if row.get("date_hired"):
                        try:
                            hired_date = datetime.date.fromisoformat(row["date_hired"])
                        except ValueError as exc:
                            raise ValueError(f"Row {line_number}: date_hired must use YYYY-MM-DD and means the employment start date.") from exc
                    salary = staff.salary if staff else Decimal("0")
                    if row.get("salary") and (request.user.is_superuser or request.user.role in {User.Role.SUPER_ADMIN, User.Role.MANAGER}):
                        try:
                            salary = Decimal(row["salary"])
                        except InvalidOperation as exc:
                            raise ValueError(f"Row {line_number}: salary must be a valid amount.") from exc
                        if salary < 0:
                            raise ValueError(f"Row {line_number}: salary cannot be negative.")

                    if staff:
                        staff.user.first_name = first_name
                        staff.user.last_name = last_name
                        staff.user.email = row.get("email", "")
                        staff.user.phone_number = row.get("phone_number", "")
                        staff.user.save(update_fields=["first_name", "last_name", "email", "phone_number", "updated_at"])
                        staff.job_title = job_title
                        staff.department = department
                        staff.date_hired = hired_date
                        staff.national_id = row.get("national_id", "")
                        staff.kra_pin = row.get("kra_pin", "")
                        staff.salary = salary
                        staff.save()
                        updated += 1
                    else:
                        base_username = make_slug(staff_id).replace("-", "_")[:140] or "teacher"
                        username = base_username
                        suffix = 1
                        while User.objects.filter(username=username).exists():
                            suffix += 1
                            username = f"{base_username}_{suffix}"
                        temporary_password = get_random_string(16)
                        teacher_user = User.objects.create_user(
                            username=username, password=temporary_password,
                            first_name=first_name, last_name=last_name,
                            email=row.get("email", ""), phone_number=row.get("phone_number", ""),
                            role=User.Role.TEACHER, must_change_password=True,
                        )
                        Staff.objects.create(
                            user=teacher_user, school=school, staff_id=staff_id,
                            job_title=job_title, department=department, date_hired=hired_date,
                            national_id=row.get("national_id", ""), kra_pin=row.get("kra_pin", ""),
                            salary=salary,
                        )
                        credential_rows.append((teacher_user.username, temporary_password))
                        created += 1

            if created or updated:
                log_audit(
                    actor=request.user,
                    action=AuditLog.Action.CREATE if created else AuditLog.Action.UPDATE,
                    request=request, target_model="Staff", target_object_id="bulk-import",
                    description=f"Imported teacher records for {school.name}: {created} created, {updated} updated.",
                )
            if credential_rows:
                response = HttpResponse(content_type="text/csv; charset=utf-8")
                response["Content-Disposition"] = 'attachment; filename="new_teacher_temporary_credentials.csv"'
                writer = csv.writer(response)
                writer.writerow(["username", "temporary_password", "note"])
                for username, password in credential_rows:
                    writer.writerow([username, password, "Change password at first sign-in"])
                return response
            messages.success(request, f"Teacher import complete: {updated} existing teacher record(s) updated.")
            return redirect("dashboard:staff_admin_staff_list")
        except (ValueError, TypeError, KeyError, InvalidOperation, IntegrityError) as exc:
            return HttpResponseForbidden(str(exc))


class StaffAdminStaffDetailView(StaffAdminRequiredMixin, View):
    """Spec §6 'Edit staff', 'Deactivate staff', 'Qualifications',
    'Certifications', 'Emergency contacts'."""

    template_name = "dashboard/staff_admin/staff_detail.html"
    active_nav = "staff"
    deputy_write_allowed = True

    def get_staff(self, request, staff_id):
        queryset = Staff.objects.select_related("user", "school")
        if not (request.user.is_superuser or request.user.role == User.Role.SUPER_ADMIN):
            queryset = queryset.filter(school=self.get_school(request))
        if request.user.role in {User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL}:
            queryset = queryset.filter(user__role=User.Role.TEACHER)
        return get_object_or_404(queryset, pk=staff_id)

    def get(self, request, staff_id):
        staff = self.get_staff(request, staff_id)
        return render(request, self.template_name, {
            "staff": staff, "active": self.active_nav,
            "qualifications": staff.qualifications.all(),
            "employment_statuses": Staff.EmploymentStatus.choices,
            "can_view_salary": request.user.is_superuser or request.user.role in {User.Role.SUPER_ADMIN, User.Role.MANAGER},
            "departments": Department.objects.filter(school=staff.school, is_active=True),
        })

    def post(self, request, staff_id):
        staff = self.get_staff(request, staff_id)
        action = request.POST.get("action")

        if action == "deactivate":
            deactivate_staff(
                staff=staff, deactivated_by=request.user,
                reason=request.POST.get("reason", ""), request=request,
            )
        elif action == "reactivate":
            reactivate_staff(staff=staff, reactivated_by=request.user, request=request)
        else:
            # Edit profile fields.
            staff.user.first_name = request.POST.get("first_name", staff.user.first_name).strip()
            staff.user.last_name = request.POST.get("last_name", staff.user.last_name).strip()
            staff.user.email = request.POST.get("email", staff.user.email).strip()
            staff.user.phone_number = request.POST.get("phone_number", staff.user.phone_number).strip()
            staff.user.save(update_fields=["first_name", "last_name", "email", "phone_number", "updated_at"])
            staff.job_title = request.POST.get("job_title", staff.job_title)
            if "department_id" in request.POST:
                department_id = request.POST.get("department_id", "").strip()
                staff.department = get_object_or_404(Department, pk=department_id, school=staff.school) if department_id else None
            if request.POST.get("date_hired"):
                try:
                    staff.date_hired = datetime.date.fromisoformat(request.POST["date_hired"])
                except ValueError:
                    return HttpResponseForbidden("Date hired must be a valid date.")
            staff.national_id = request.POST.get("national_id", staff.national_id).strip()
            staff.kra_pin = request.POST.get("kra_pin", staff.kra_pin).strip()
            staff.emergency_contact_name = request.POST.get(
                "emergency_contact_name", staff.emergency_contact_name
            )
            staff.emergency_contact_phone = request.POST.get(
                "emergency_contact_phone", staff.emergency_contact_phone
            )
            if request.user.is_superuser or request.user.role == User.Role.MANAGER:
                try:
                    salary = Decimal(request.POST.get("salary") or staff.salary or "0")
                except InvalidOperation:
                    return HttpResponseForbidden("Enter a valid salary amount.")
                if salary < 0:
                    return HttpResponseForbidden("Salary cannot be negative.")
                staff.salary = salary
            if request.FILES.get("photo"):
                try:
                    staff.photo = validate_upload(request.FILES["photo"], validate_image_content, 5)
                except (ValidationError, ValueError, FileValidationError) as exc:
                    return HttpResponseForbidden(str(exc))
            staff.save()
        return redirect("dashboard:staff_admin_staff_detail", staff_id=staff.pk)


class StaffAdminAttendanceView(StaffAdminRequiredMixin, TemplateView):
    """Spec §6 'Staff attendance' — mark attendance for all staff on a
    given date."""

    template_name = "dashboard/staff_admin/attendance.html"
    active_nav = "staff_attendance"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        target_date = self.request.GET.get("date") or datetime.date.today().isoformat()

        staff_qs = Staff.objects.filter(school=school, is_active=True).select_related("user") if school else Staff.objects.none()
        if self.request.user.role in {User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL}:
            staff_qs = staff_qs.filter(user__role=User.Role.TEACHER)
        existing = {
            r.staff_id: r for r in StaffAttendanceRecord.objects.filter(
                staff__school=school, date=target_date
            )
        } if school else {}
        staff_rows = [{"staff": s, "record": existing.get(s.pk)} for s in staff_qs]

        context.update({
            "school": school, "staff_rows": staff_rows, "target_date": target_date,
            "status_choices": StaffAttendanceRecord.Status.choices,
        })
        return context

    def post(self, request):
        school = self.get_school(request)
        target_date = request.POST.get("date")
        staff_qs = Staff.objects.filter(school=school, is_active=True)
        if request.user.role in {User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL}:
            staff_qs = staff_qs.filter(user__role=User.Role.TEACHER)
        for staff in staff_qs:
            status = request.POST.get(f"status_{staff.pk}")
            if not status:
                continue
            record_staff_attendance(
                staff=staff, date=target_date, status=status, recorded_by=request.user,
                notes=request.POST.get(f"notes_{staff.pk}", ""), request=request,
            )
        return redirect(f"{reverse('dashboard:staff_admin_attendance')}?date={target_date}")


class StaffAdminLeaveRequestsView(StaffAdminRequiredMixin, TemplateView):
    allowed_roles = [User.Role.MANAGER, User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL]
    """Spec §6 leave workflow — the Staff Admin review/approve/reject
    step. Approval/rejection reuses services.decide_leave_request(),
    which sends the required notification (Phase 15)."""

    template_name = "dashboard/staff_admin/leave_request.html"
    active_nav = "leave"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        requests_qs = LeaveRequest.objects.filter(
            staff__school=school
        ).select_related("staff__user", "reviewed_by").order_by("-requested_at") if school else []
        if self.request.user.role in {User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL} and school:
            requests_qs = requests_qs.filter(staff__user__role=User.Role.TEACHER)
        context.update({"school": school, "leave_requests": requests_qs})
        return context

    def post(self, request):
        school = self.get_school(request)
        leave_request = get_object_or_404(
            LeaveRequest, pk=request.POST.get("leave_request_id"), staff__school=school
        )
        if request.user.role in {User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL} and leave_request.staff.user.role != User.Role.TEACHER:
            raise Http404("Leave request not found.")
        action = request.POST.get("action")
        if action not in {"approve", "reject"}:
            return HttpResponseForbidden("Select approve or reject.")
        approve = action == "approve"
        try:
            decide_leave_request(
                leave_request=leave_request, approve=approve, decided_by=request.user,
                decision_notes=request.POST.get("decision_notes", ""), request=request,
            )
        except ValueError as exc:
            return HttpResponseForbidden(str(exc))
        return redirect("dashboard:staff_admin_leave_requests")


class StaffAdminWorkloadView(StaffAdminRequiredMixin, TemplateView):
    """Spec §6 'Staff workload': assigned classes, subjects, teaching
    hours, timetable. Read-only — reuses Phase 5/14 data via
    compute_staff_workload(), no new write path."""

    template_name = "dashboard/staff_admin/workload.html"
    allowed_roles = [User.Role.MANAGER, User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL]
    active_nav = "workload"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        term = Term.objects.filter(academic_year__school=school, is_current=True).first() if school else None

        rows = []
        if term:
            workload_staff = Staff.objects.filter(school=school, is_active=True).select_related("user")
            if self.request.user.role == User.Role.DEPUTY_PRINCIPAL:
                workload_staff = workload_staff.filter(user__role=User.Role.TEACHER)
            for staff in workload_staff:
                workload = compute_staff_workload(staff=staff, term=term)
                rows.append({"staff": staff, "workload": workload})

        context.update({"school": school, "term": term, "workload_rows": rows})
        return context


class MyLeaveRequestsView(TeacherRequiredMixin, TemplateView):
    """Teacher self-service leave requests and request history."""

    template_name = "dashboard/staff_self_service/my_leave_requests.html"
    active_nav = "leave"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        staff = self.get_staff(self.request)
        context.update({
            "staff": staff,
            "leave_requests": staff.leave_requests.select_related("reviewed_by").order_by("-requested_at"),
            "leave_types": LeaveRequest.LeaveType.choices,
            "active": self.active_nav,
        })
        return context

    def post(self, request):
        staff = self.get_staff(request)
        try:
            submit_leave_request(
                staff=staff, leave_type=request.POST.get("leave_type"),
                start_date=request.POST.get("start_date"),
                end_date=request.POST.get("end_date"),
                start_time=request.POST.get("start_time"),
                end_time=request.POST.get("end_time"),
                reason=request.POST.get("reason", ""), request=request,
            )
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect("dashboard:my_leave_requests")
        messages.success(request, "Your leave request was sent to the school manager for review.")
        return redirect("dashboard:my_leave_requests")



class AcademicAdminRequiredMixin(RoleRequiredMixin):
    allowed_roles = [
        User.Role.MANAGER, User.Role.PRINCIPAL,
    ]
    active_nav = None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active"] = self.active_nav
        return context

    def get_school(self, request):
        from .models import School
        if hasattr(request.user, "staff_profile"):
            return request.user.staff_profile.school
        schools = School.objects.filter(is_active=True)
        return schools.first() if schools.count() == 1 else None


class PrincipalConfigurationView(AcademicAdminRequiredMixin, TemplateView):
    """Frontend configuration for the school principal.

    All writes are school-scoped and use the existing curriculum, guardian,
    enrollment, and assessment models. Structure creation also materializes
    mark-entry Assessment rows for each relevant class subject, so teachers
    only enter physical-exam marks.
    """
    template_name = "dashboard/academic_admin/configuration.html"
    active_nav = "configuration"
    allowed_roles = [User.Role.MANAGER, User.Role.PRINCIPAL]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        classes = (
            Class.objects.filter(school=school, is_active=True)
            .select_related("curriculum", "program")
            .prefetch_related("streams")
            .annotate(
                configured_subject_count=Count(
                    "class_subjects", filter=Q(class_subjects__is_active=True)
                )
            )
            if school else Class.objects.none()
        )
        curricula = Curriculum.objects.filter(school=school, is_active=True) if school else Curriculum.objects.none()
        subjects = Subject.objects.filter(school=school, is_active=True).select_related("department") if school else Subject.objects.none()
        class_subjects = (
            ClassSubject.objects.filter(class_group__school=school, is_active=True)
            .select_related("class_group__curriculum", "class_group__program", "subject")
            if school else ClassSubject.objects.none()
        )
        teaching_staff = Staff.objects.filter(
            school=school, is_active=True,
            employment_status=Staff.EmploymentStatus.ACTIVE,
        ).select_related("user") if school else Staff.objects.none()
        if self.request.user.role in {User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL}:
            teaching_staff = teaching_staff.filter(user__role=User.Role.TEACHER)
        context.update({
            "school": school,
            "classes": classes,
            "curricula": curricula,
            "subjects": subjects,
            "departments": Department.objects.filter(school=school, is_active=True) if school else [],
            "class_subjects": class_subjects,
            "teachers": teaching_staff,
            "students": Student.objects.filter(school=school, is_active=True).select_related("user", "current_class") if school else [],
            "guardians": Guardian.objects.filter(school=school, is_active=True) if school and self.request.user.role in {User.Role.MANAGER, User.Role.PRINCIPAL} else [],
            "academic_years": AcademicYear.objects.filter(school=school).prefetch_related("terms") if school else [],
            "terms": Term.objects.filter(academic_year__school=school) if school else [],
            "assessment_types": AssessmentType.objects.filter(school=school, is_active=True) if school else [],
            "structures": AssessmentStructure.objects.filter(school=school).select_related("term", "subject").prefetch_related("components__assessment_type") if school else [],
            "grading_schemes": GradingScheme.objects.filter(school=school, is_active=True).prefetch_related("bands") if school else [],
            "report_templates": ReportTemplate.objects.filter(school=school, is_active=True) if school else [],
            "template_keys": ReportTemplate.TemplateKey.choices,
            "teachers_for_heads": teaching_staff,
        })
        edit_type = self.request.GET.get("edit")
        edit_id = self.request.GET.get("id")
        edit_models = {
            "department": (Department, {"school": school}), "academic_year": (AcademicYear, {"school": school}),
            "term": (Term, {"academic_year__school": school}), "class": (Class, {"school": school}),
            "curriculum": (Curriculum, {"school": school}),
            "stream": (Stream, {"class_group__school": school}), "subject": (Subject, {"school": school}),
            "assessment_type": (AssessmentType, {"school": school}), "grading_scheme": (GradingScheme, {"school": school}),
            "report_template": (ReportTemplate, {"school": school}), "structure": (AssessmentStructure, {"school": school}),
        }
        if edit_type in edit_models and edit_id:
            model, filters = edit_models[edit_type]
            context["edit_type"] = edit_type
            context["edit_object"] = get_object_or_404(model, pk=edit_id, **filters)
        return context

    def post(self, request):
        school = self.get_school(request)
        action = request.POST.get("action")
        if request.user.role == User.Role.DEPUTY_PRINCIPAL:
            return HttpResponseForbidden("You do not have access to this operation.")
        try:
            if action == "update_module":
                module = request.POST.get("module")
                obj_id = request.POST.get("object_id")
                if module == "department":
                    obj = get_object_or_404(Department, pk=obj_id, school=school); obj.name = request.POST.get("name", "").strip(); obj.code = request.POST.get("code", "").strip(); obj.save(update_fields=["name", "code", "updated_at"])
                elif module == "academic_year":
                    obj = get_object_or_404(AcademicYear, pk=obj_id, school=school); obj.name = request.POST.get("name", "").strip(); obj.start_date = datetime.date.fromisoformat(request.POST.get("start_date")); obj.end_date = datetime.date.fromisoformat(request.POST.get("end_date")); obj.is_current = request.POST.get("is_current") == "on"; obj.save()
                elif module == "term":
                    obj = get_object_or_404(Term, pk=obj_id, academic_year__school=school); obj.name = request.POST.get("name", "").strip(); obj.term_number = int(request.POST.get("term_number")); obj.start_date = datetime.date.fromisoformat(request.POST.get("start_date")); obj.end_date = datetime.date.fromisoformat(request.POST.get("end_date")); obj.is_current = request.POST.get("is_current") == "on"; obj.save()
                elif module == "class":
                    obj = get_object_or_404(Class, pk=obj_id, school=school); obj.name = request.POST.get("name", "").strip(); obj.level_order = int(request.POST.get("level_order") or 0); obj.curriculum = get_object_or_404(Curriculum, pk=request.POST.get("curriculum_id"), school=school, is_active=True); obj.save(update_fields=["name", "level_order", "curriculum", "updated_at"])
                elif module == "curriculum":
                    obj = get_object_or_404(Curriculum, pk=obj_id, school=school); obj.name = request.POST.get("name", "").strip(); obj.code = request.POST.get("code", "").strip().upper(); obj.save(update_fields=["name", "code", "updated_at"])
                elif module == "stream":
                    obj = get_object_or_404(Stream, pk=obj_id, class_group__school=school); obj.name = request.POST.get("name", "").strip(); obj.capacity = int(request.POST.get("capacity") or 0); obj.save(update_fields=["name", "capacity", "updated_at"])
                elif module == "subject":
                    obj = get_object_or_404(Subject, pk=obj_id, school=school); obj.name = request.POST.get("name", "").strip(); obj.code = request.POST.get("code", "").strip(); obj.description = request.POST.get("description", "").strip(); obj.save(update_fields=["name", "code", "description", "updated_at"])
                elif module == "assessment_type":
                    obj = get_object_or_404(AssessmentType, pk=obj_id, school=school); obj.name = request.POST.get("name", "").strip(); obj.code = request.POST.get("code", "").strip().upper(); obj.save(update_fields=["name", "code", "updated_at"])
                elif module == "grading_scheme":
                    obj = get_object_or_404(GradingScheme, pk=obj_id, school=school); obj.name = request.POST.get("name", "").strip(); obj.is_default = request.POST.get("is_default") == "on"; obj.save()
                elif module == "report_template":
                    obj = get_object_or_404(ReportTemplate, pk=obj_id, school=school); obj.name = request.POST.get("name", "").strip(); obj.footer_text = request.POST.get("footer_text", "").strip(); obj.is_default = request.POST.get("is_default") == "on"; obj.save(update_fields=["name", "footer_text", "is_default", "updated_at"])
                elif module == "structure":
                    obj = get_object_or_404(AssessmentStructure, pk=obj_id, school=school); obj.name = request.POST.get("name", "").strip(); obj.save(update_fields=["name", "updated_at"])
                else:
                    return HttpResponseForbidden("Unsupported module edit.")
            elif action == "add_department":
                head_queryset = User.objects.filter(staff_profile__school=school)
                if request.user.role in {User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL}:
                    head_queryset = head_queryset.filter(role=User.Role.TEACHER)
                head = head_queryset.filter(pk=request.POST.get("head_id")).first() if request.POST.get("head_id") else None
                Department.objects.create(school=school, head=head, name=request.POST.get("name", "").strip(), code=request.POST.get("code", "").strip())
            elif action == "add_curriculum":
                code = request.POST.get("code", "").strip().upper()
                name = request.POST.get("name", "").strip()
                duplicate = Curriculum.objects.filter(school=school).filter(
                    Q(code__iexact=code) | Q(name__iexact=name)
                ).exists()
                if duplicate:
                    messages.error(request, "That curriculum already exists.")
                else:
                    try:
                        Curriculum.objects.create(
                            school=school, code=code, name=name,
                            description=request.POST.get("description", "").strip(),
                        )
                    except IntegrityError:
                        messages.error(request, "That curriculum already exists.")
            elif action == "add_academic_year":
                AcademicYear.objects.create(school=school, name=request.POST.get("name", "").strip(), start_date=datetime.date.fromisoformat(request.POST.get("start_date")), end_date=datetime.date.fromisoformat(request.POST.get("end_date")), is_current=request.POST.get("is_current") == "on")
            elif action == "add_term":
                year = get_object_or_404(AcademicYear, pk=request.POST.get("academic_year_id"), school=school)
                Term.objects.create(academic_year=year, name=request.POST.get("name", "").strip(), term_number=int(request.POST.get("term_number")), start_date=datetime.date.fromisoformat(request.POST.get("start_date")), end_date=datetime.date.fromisoformat(request.POST.get("end_date")), is_current=request.POST.get("is_current") == "on")
            elif action == "add_stream":
                class_group = get_object_or_404(Class, pk=request.POST.get("class_id"), school=school)
                Stream.objects.create(class_group=class_group, name=request.POST.get("name", "").strip(), capacity=int(request.POST.get("capacity") or 0))
            elif action == "add_grading_scheme":
                GradingScheme.objects.create(school=school, name=request.POST.get("name", "").strip(), is_default=request.POST.get("is_default") == "on")
            elif action == "add_grade_band":
                scheme = get_object_or_404(GradingScheme, pk=request.POST.get("scheme_id"), school=school)
                GradeBand.objects.create(scheme=scheme, min_mark=Decimal(request.POST.get("min_mark")), max_mark=Decimal(request.POST.get("max_mark")), grade=request.POST.get("grade", "").strip(), grade_point=Decimal(request.POST.get("grade_point") or "0"), remark=request.POST.get("remark", "").strip())
            elif action == "add_report_template":
                ReportTemplate.objects.create(school=school, name=request.POST.get("name", "").strip(), template_key=request.POST.get("template_key") or ReportTemplate.TemplateKey.DEFAULT, show_position=request.POST.get("show_position") == "on", show_gpa=request.POST.get("show_gpa") == "on", show_attendance=request.POST.get("show_attendance") == "on", footer_text=request.POST.get("footer_text", "").strip(), is_default=request.POST.get("is_default") == "on")
            elif action == "add_class":
                department = Department.objects.filter(pk=request.POST.get("department_id"), school=school).first() if request.POST.get("department_id") else None
                class_teacher = User.objects.filter(pk=request.POST.get("class_teacher_id"), staff_profile__school=school, role=User.Role.TEACHER).first() if request.POST.get("class_teacher_id") else None
                curriculum = get_object_or_404(Curriculum, pk=request.POST.get("curriculum_id"), school=school, is_active=True)
                name = request.POST.get("name", "").strip()
                existing_class = Class.objects.filter(
                    curriculum=curriculum, name__iexact=name
                ).first()
                if existing_class:
                    if not existing_class.is_active:
                        existing_class.is_active = True
                        existing_class.save(update_fields=["is_active", "updated_at"])
                    messages.error(
                        request,
                        "That class already exists in this curriculum and is available in the class lists.",
                    )
                else:
                    try:
                        Class.objects.create(
                            school=school, curriculum=curriculum,
                            department=department, class_teacher=class_teacher,
                            name=name,
                            level_order=int(request.POST.get("level_order") or 0),
                        )
                    except IntegrityError:
                        messages.error(request, "That class already exists in this curriculum.")
            elif action == "add_subject":
                department = Department.objects.filter(pk=request.POST.get("department_id"), school=school).first() if request.POST.get("department_id") else None
                Subject.objects.create(school=school, code=request.POST.get("code", "").strip(), name=request.POST.get("name", "").strip(), description=request.POST.get("description", "").strip(), department=department)
            elif action == "assign_subject":
                class_group = get_object_or_404(Class, pk=request.POST.get("class_id"), school=school)
                subject = get_object_or_404(Subject, pk=request.POST.get("subject_id"), school=school)
                weekly_lessons = int(request.POST.get("weekly_lessons") or 0)
                double_lessons = int(request.POST.get("double_lessons_per_week") or 0)
                if weekly_lessons < 0 or double_lessons < 0 or double_lessons * 2 > weekly_lessons:
                    messages.error(
                        request,
                        "Enter valid lesson counts; each double lesson uses two of the weekly lesson periods.",
                    )
                    return redirect("dashboard:principal_configuration")
                class_subject, _ = ClassSubject.objects.update_or_create(
                    class_group=class_group,
                    subject=subject,
                    defaults={
                        "weekly_lessons": weekly_lessons,
                        "double_lessons_per_week": double_lessons,
                        "is_compulsory": request.POST.get("is_compulsory") == "on",
                    },
                )
                for structure in AssessmentStructure.objects.filter(school=school, term__academic_year__school=school, is_active=True).filter(Q(subject__isnull=True) | Q(subject=subject)).distinct():
                    create_assessments_for_structure(structure=structure, created_by=request.user, request=request)
            elif action == "assign_teacher":
                class_subject = get_object_or_404(ClassSubject, pk=request.POST.get("class_subject_id"), class_group__school=school)
                teacher_queryset = Staff.objects.filter(school=school, is_active=True)
                if request.user.role in {User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL}:
                    teacher_queryset = teacher_queryset.filter(user__role=User.Role.TEACHER)
                teacher = get_object_or_404(teacher_queryset, pk=request.POST.get("teacher_id"))
                term = get_object_or_404(Term, pk=request.POST.get("term_id"), academic_year__school=school)
                with transaction.atomic():
                    teaching_assignment, _ = TeachingAssignment.objects.update_or_create(
                        class_subject=class_subject, term=term,
                        defaults={"teacher": teacher, "is_active": True},
                    )
                    result = attach_teacher_to_scheduled_lessons(
                        teaching_assignment=teaching_assignment,
                        assigned_by=request.user, request=request,
                    )
                if not result["total"]:
                    messages.success(
                        request,
                        "Teacher assigned. Existing timetable lessons will use this assignment when they are generated.",
                    )
                elif result["unassigned"]:
                    messages.warning(
                        request,
                        f"Teacher assigned to {result['attached']} of {result['total']} lessons. "
                        f"{result['unassigned']} lesson(s) remain unassigned because no clash-free period was available.",
                    )
                else:
                    messages.success(
                        request,
                        f"Teacher assigned to {result['total']} timetable lesson(s)."
                        + (f" {result['moved']} lesson(s) moved to free periods." if result["moved"] else ""),
                    )
            elif action == "enroll_student":
                student = get_object_or_404(Student, pk=request.POST.get("student_id"), school=school)
                class_subject = get_object_or_404(ClassSubject, pk=request.POST.get("class_subject_id"), class_group__school=school)
                academic_year = get_object_or_404(AcademicYear, pk=request.POST.get("academic_year_id"), school=school)
                Enrollment.objects.get_or_create(student=student, class_subject=class_subject, academic_year=academic_year, defaults={"status": Enrollment.Status.ENROLLED})
                if student.current_class_id != class_subject.class_group_id:
                    student.current_class = class_subject.class_group
                    student.save(update_fields=["current_class", "updated_at"])
                ensure_current_term_invoice_for_student(
                    student=student, issued_by=request.user, request=request,
                )
            elif action == "link_guardian":
                student = get_object_or_404(Student, pk=request.POST.get("student_id"), school=school)
                guardian = get_object_or_404(Guardian, pk=request.POST.get("guardian_id"), school=school)
                StudentGuardian.objects.update_or_create(student=student, guardian=guardian, defaults={"is_primary_contact": request.POST.get("is_primary_contact") == "on", "is_billing_contact": request.POST.get("is_billing_contact") == "on"})
            elif action == "add_assessment_type":
                AssessmentType.objects.create(school=school, name=request.POST.get("name", "").strip(), code=request.POST.get("code", "").strip().upper())
            elif action == "add_structure":
                term = get_object_or_404(Term, pk=request.POST.get("term_id"), academic_year__school=school)
                subject = Subject.objects.filter(pk=request.POST.get("subject_id"), school=school).first() if request.POST.get("subject_id") else None
                type_ids = request.POST.getlist("component_type_id")
                weights = request.POST.getlist("component_weight")
                max_marks = request.POST.getlist("component_max_marks")
                if not type_ids or sum(Decimal(value or "0") for value in weights) != Decimal("100"):
                    return HttpResponseForbidden("Assessment component weights must total exactly 100%.")
                structure = AssessmentStructure.objects.create(school=school, term=term, subject=subject, name=request.POST.get("structure_name", "").strip())
                for order, (type_id, weight, maximum) in enumerate(zip(type_ids, weights, max_marks, strict=False), start=1):
                    assessment_type = get_object_or_404(AssessmentType, pk=type_id, school=school, is_active=True)
                    AssessmentComponent.objects.create(structure=structure, assessment_type=assessment_type, weight_percentage=Decimal(weight), max_marks=Decimal(maximum or "100"), order=order)
                create_assessments_for_structure(structure=structure, created_by=request.user, request=request)
            else:
                return HttpResponseForbidden("Unsupported configuration action.")
        except IntegrityError:
            messages.error(
                request,
                "This configuration conflicts with an existing record. Review the selected details and try again.",
            )
        except (ValueError, TypeError) as exc:
            messages.error(request, str(exc))
        return redirect("dashboard:principal_configuration")


class AcademicAdminDashboardView(AcademicAdminRequiredMixin, TemplateView):
    template_name = "dashboard/academic_admin/overview.html"
    active_nav = "overview"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        summary = compute_school_academic_summary(school=school) if school else {}
        attendance = compute_school_attendance_summary(school=school) if school else {}
        class_rows = []
        assessment_rows = []
        fee_class_chart = []
        gender_chart = []
        teachers_count = staff_count = 0
        if school:
            class_rows = list(
                Class.objects.filter(school=school, is_active=True)
                .annotate(student_count=Count("students", filter=Q(students__is_active=True)))
                .order_by("level_order", "name")
                .values("name", "curriculum__name", "student_count")
            )
            from django.db.models import Count as _Count
            status_counts = dict(
                Assessment.objects.filter(
                    class_subject__class_group__school=school
                ).values_list("workflow_status").annotate(
                    count=_Count("pk")
                ).values_list("workflow_status", "count")
            )
            assessment_rows = [
                {"label": label, "count": status_counts.get(code, 0)}
                for code, label in Assessment.WorkflowStatus.choices
            ]
            from django.db.models import DecimalField, ExpressionWrapper, F, OuterRef, Subquery, Sum, Value
            from django.db.models.functions import Coalesce

            can_view_finance_chart = self.request.user.role == User.Role.MANAGER
            current_term = Term.objects.filter(
                academic_year__school=school, academic_year__is_current=True, is_current=True,
            ).first() if can_view_finance_chart else None
            grouped_fees = {}
            if current_term:
                money = DecimalField(max_digits=14, decimal_places=2)
                zero = Value(Decimal("0"), output_field=money)
                invoices = Invoice.objects.filter(
                    school=school, term=current_term,
                ).exclude(status=Invoice.Status.CANCELLED)
                direct_paid = Payment.objects.filter(
                    invoice_id=OuterRef("pk"), status=Payment.Status.COMPLETED,
                ).order_by().values("invoice_id").annotate(total=Sum("amount")).values("total")[:1]
                allocated_paid = PaymentAllocation.objects.filter(
                    invoice_id=OuterRef("pk"), payment__status=Payment.Status.COMPLETED,
                ).order_by().values("invoice_id").annotate(total=Sum("amount")).values("total")[:1]
                direct_refunds = Refund.objects.filter(
                    payment__invoice_id=OuterRef("pk"), payment__status=Payment.Status.COMPLETED,
                    status=Refund.Status.COMPLETED,
                ).order_by().values("payment__invoice_id").annotate(total=Sum("amount")).values("total")[:1]
                allocated_refunds = Refund.objects.filter(
                    payment__status=Payment.Status.COMPLETED,
                    payment__allocations__invoice_id=OuterRef("pk"),
                    status=Refund.Status.COMPLETED,
                ).order_by().values("payment__allocations__invoice_id").annotate(
                    total=Sum(ExpressionWrapper(
                        F("amount") * F("payment__allocations__amount") / F("payment__amount"),
                        output_field=money,
                    ))
                ).values("total")[:1]
                invoices = invoices.annotate(
                    _direct_paid=Coalesce(Subquery(direct_paid, output_field=money), zero),
                    _allocated_paid=Coalesce(Subquery(allocated_paid, output_field=money), zero),
                    _direct_refunds=Coalesce(Subquery(direct_refunds, output_field=money), zero),
                    _allocated_refunds=Coalesce(Subquery(allocated_refunds, output_field=money), zero),
                ).annotate(net_paid=ExpressionWrapper(
                    F("_direct_paid") + F("_allocated_paid") - F("_direct_refunds") - F("_allocated_refunds"),
                    output_field=money,
                ))
                grouped_fees = {
                    row["chart_class_id"]: row
                    for row in invoices.annotate(
                        chart_class_id=Coalesce(F("student__current_class_id"), F("fee_structure__class_group_id")),
                    ).values("chart_class_id").annotate(
                        total_billed=Sum("total_amount"), total_paid=Sum("net_paid"),
                    )
                }
            fee_class_chart = [
                {
                    "name": f"{row['curriculum__name']} · {row['name']}" if row["curriculum__name"] else row["name"],
                    "total_billed": float(grouped_fees.get(row["id"], {}).get("total_billed") or 0),
                    "total_paid": float(grouped_fees.get(row["id"], {}).get("total_paid") or 0),
                }
                for row in Class.objects.filter(school=school, is_active=True)
                .order_by("curriculum__name", "level_order", "name").values("id", "name", "curriculum__name")
            ] if can_view_finance_chart else []
            gender_counts = {
                row["gender"]: row["count"]
                for row in Student.objects.filter(
                    school=school, is_active=True, gender__in=Student.Gender.values,
                ).values("gender").annotate(count=Count("pk"))
            }
            recorded_gender_total = sum(gender_counts.values())
            gender_chart = [
                {"label": label, "count": gender_counts.get(value, 0),
                 "percentage": round(gender_counts.get(value, 0) * 100 / recorded_gender_total, 1) if recorded_gender_total else 0}
                for value, label in Student.Gender.choices
            ]
            teachers_count = Staff.objects.filter(
                school=school, is_active=True,
                user__role=User.Role.TEACHER,
            ).count()
            staff_count = Staff.objects.filter(school=school, is_active=True).count()
        context.update({
            "school": school,
            "summary": summary,
            "attendance_summary": attendance,
            "class_chart": class_rows,
            "assessment_chart": assessment_rows,
            "fee_class_chart": fee_class_chart,
            "gender_chart": gender_chart,
            "teachers_count": teachers_count,
            "staff_count": staff_count,
            "student_gender_recorded": sum(item["count"] for item in gender_chart),
        })
        return context


class AcademicAdminStudentsView(AcademicAdminRequiredMixin, TemplateView):
    """Spec §7 'Student profiles', 'Classes', 'Streams', 'Student
    status'. List + search + register-student action."""

    template_name = "dashboard/academic_admin/students.html"
    active_nav = "students"
    allowed_roles = [User.Role.MANAGER, User.Role.PRINCIPAL]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        students_qs = Student.objects.filter(school=school).select_related(
            "user", "current_class__curriculum", "current_stream"
        ).order_by("current_class__name", "user__last_name", "user__first_name", "admission_number") if school else Student.objects.none()

        class_id = self.request.GET.get("class_id", "").strip()
        if class_id.isdigit():
            students_qs = students_qs.filter(current_class_id=class_id)
        else:
            class_id = ""
        curriculum_id = self.request.GET.get("curriculum_id", "").strip()
        if curriculum_id.isdigit():
            students_qs = students_qs.filter(current_class__curriculum_id=curriculum_id)
        else:
            curriculum_id = ""

        gender_filter = self.request.GET.get("gender", "").strip()
        if gender_filter in Student.Gender.values:
            students_qs = students_qs.filter(gender=gender_filter)
        else:
            gender_filter = ""
        status_filter = self.request.GET.get("status", "").strip()
        if status_filter in Student.Status.values:
            students_qs = students_qs.filter(status=status_filter)
        else:
            status_filter = ""

        search = self.request.GET.get("q", "").strip()
        if search:
            students_qs = students_qs.filter(
                Q(admission_number__icontains=search) | Q(user__first_name__icontains=search)
                | Q(user__last_name__icontains=search)
            )

        sort_by = self.request.GET.get("sort", "class")
        sort_options = {
            "class": "current_class__name", "name": "user__last_name",
            "admission_number": "admission_number", "gender": "gender", "status": "status",
        }
        if sort_by not in sort_options:
            sort_by = "class"
        direction = "-" if self.request.GET.get("direction") == "desc" else ""
        students_qs = students_qs.order_by(f"{direction}{sort_options[sort_by]}", "user__first_name", "admission_number")

        from django.core.paginator import Paginator
        page_size_raw = self.request.GET.get("page_size", "25")
        page_size = int(page_size_raw) if page_size_raw in {"25", "50", "200"} else 25
        paginator = Paginator(students_qs, page_size)
        page_obj = paginator.get_page(self.request.GET.get("page"))
        grouped = {}
        for student in page_obj.object_list:
            label = student.current_class.display_name if student.current_class_id else "No class assigned"
            grouped.setdefault(label, []).append(student)
        student_groups = [{"class_name": label, "students": rows} for label, rows in grouped.items()]
        context.update({
            "school": school, "students": page_obj, "student_groups": student_groups,
            "page_obj": page_obj, "search": search, "page_size": page_size,
            "selected_class_id": class_id,
            "selected_curriculum_id": curriculum_id,
            "selected_gender": gender_filter, "selected_status": status_filter,
            "sort_by": sort_by, "direction": self.request.GET.get("direction", "asc"),
            "status_choices": Student.Status.choices,
            "gender_choices": Student.Gender.choices,
            "classes": Class.objects.filter(school=school, is_active=True).select_related("curriculum").order_by("curriculum__name", "level_order", "name") if school else [],
            "curricula": Curriculum.objects.filter(school=school, is_active=True).order_by("name") if school else [],
            "transport_routes": FeeStructureTransport.objects.filter(
                structure__school=school, structure__academic_year__is_current=True,
                structure__is_active=True,
            ).values_list("route_name", flat=True).distinct().order_by("route_name") if school else [],
            "gender_choices": Student.Gender.choices,
        })
        return context

    def post(self, request):
        if request.user.role == User.Role.DEPUTY_PRINCIPAL:
            return HttpResponseForbidden("Deputy Principals cannot register students.")
        school = self.get_school(request)
        gender = request.POST.get("gender", "")
        if gender not in Student.Gender.values:
            return HttpResponseForbidden("Select Male, Female, or Other for student gender.")
        try:
            current_class = Class.objects.filter(
                pk=request.POST.get("current_class_id"), school=school, is_active=True,
            ).select_related("curriculum").first() if request.POST.get("current_class_id") else None
            curriculum_id = request.POST.get("curriculum_id", "").strip()
            if current_class and (
                not current_class.curriculum_id
                or str(current_class.curriculum_id) != curriculum_id
            ):
                return HttpResponseForbidden("Select a curriculum and a class that belongs to it.")
            if curriculum_id and current_class is None:
                return HttpResponseForbidden("Select a class within the chosen curriculum.")
            if curriculum_id and not Curriculum.objects.filter(
                pk=curriculum_id, school=school, is_active=True,
            ).exists():
                return HttpResponseForbidden("Select a valid curriculum for this school.")
            transport_option = request.POST.get("transport_option", "NONE")
            transport_period = request.POST.get("transport_period", "NONE")
            transport_route = request.POST.get("transport_route", "").strip()
            if transport_option not in {"NONE", "ONE_WAY", "TWO_WAY"}:
                return HttpResponseForbidden("Select a valid transport option.")
            if transport_option != "NONE":
                if transport_period not in {"MORNING", "EVENING", "BOTH"} or not current_class:
                    return HttpResponseForbidden("Select a class and bus schedule for transport.")
                route_exists = FeeStructureTransport.objects.filter(
                    structure__school=school, structure__academic_year__is_current=True,
                    structure__is_active=True, route_name__iexact=transport_route,
                ).filter(Q(structure__class_groups=current_class) | Q(structure__class_group=current_class)).exists()
                if not route_exists:
                    return HttpResponseForbidden("Select a route configured for the student's class.")
            else:
                transport_period, transport_route = "NONE", ""
            temporary_password = request.POST.get("password") or None
            if temporary_password is None:
                from django.utils.crypto import get_random_string
                temporary_password = get_random_string(16)
            register_student(
                school=school, username=request.POST.get("username", "").strip(),
                password=temporary_password,
                first_name=request.POST.get("first_name", ""),
                last_name=request.POST.get("last_name", ""),
                email=request.POST.get("email", ""),
                admission_number=request.POST.get("admission_number", ""),
                admission_date=request.POST.get("admission_date"),
                gender=gender,
                photo=validate_upload(
                    request.FILES.get("photo"), validate_image_content, 5,
                ),
                current_class=current_class,
                transport_option=transport_option,
                transport_period=transport_period,
                transport_route=transport_route if transport_option != "NONE" else "",
                takes_coding_robotics=request.POST.get("takes_coding_robotics") == "on",
                parent_phone=request.POST.get("parent_phone", "").strip(),
                registered_by=request.user, request=request,
            )
        except (ValueError, TypeError, ValidationError) as exc:
            return HttpResponseForbidden(str(exc))
        if not request.POST.get("password"):
            messages.success(request, f"Temporary sign-in password for {request.POST.get('username', '').strip()}: {temporary_password}")
        return redirect("dashboard:academic_admin_students")


class AcademicAdminStudentImportTemplateView(AcademicAdminRequiredMixin, View):
    """Download the spreadsheet-compatible import template."""
    allowed_roles = [User.Role.MANAGER, User.Role.PRINCIPAL]
    def get(self, request):
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="student_import_template.csv"'
        writer = csv.writer(response)
        headers = ["username", "first_name", "last_name", "email", "admission_number", "admission_date", "gender", "curriculum_code", "class_name", "status"]
        example = ["student-001", "Jane", "Doe", "jane@example.com", "ADM001", "2026-01-06", "F", "CBE", "Grade 7", "ACTIVE"]
        headers += ["parent_phone", "parent_first_name", "parent_last_name", "parent_relationship"]
        example += ["+254700000000", "Mary", "Doe", "Mother"]
        writer.writerow(headers)
        writer.writerow(example)
        return response


class AcademicAdminStudentImportView(AcademicAdminRequiredMixin, View):
    """Import existing students from XLSX, CSV, or text-based PDF tables.

    Required columns are username, admission_number, admission_date, and
    class_name. Existing admission numbers are updated; new rows create the
    linked student login and place the student in the named class.
    """
    required_columns = {"username", "admission_number", "admission_date", "gender", "class_name"}
    allowed_roles = [User.Role.MANAGER, User.Role.PRINCIPAL]

    def get(self, request):
        return redirect("dashboard:academic_admin_students")

    def _rows_from_upload(self, uploaded):
        name = uploaded.name.lower()
        if name.endswith(".xlsx"):
            try:
                from openpyxl import load_workbook
            except ImportError as exc:
                raise ValueError("Excel import requires openpyxl. Install the project requirements first.") from exc
            workbook = load_workbook(uploaded, read_only=True, data_only=True)
            sheet = workbook.active
            values = list(sheet.values)
            if not values:
                return []
            headers = [str(value or "").strip().lower() for value in values[0]]
            return [dict(zip(headers, row, strict=False)) for row in values[1:] if any(row)]
        if name.endswith(".pdf"):
            from pypdf import PdfReader
            text = "\n".join(page.extract_text() or "" for page in PdfReader(uploaded).pages)
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            if not lines:
                return []
            delimiter = "\t" if "\t" in lines[0] else ","
            headers = [part.strip().lower() for part in lines[0].split(delimiter)]
            return [dict(zip(headers, line.split(delimiter), strict=False)) for line in lines[1:]]
        uploaded.seek(0)
        return list(csv.DictReader(io.TextIOWrapper(uploaded, encoding="utf-8-sig")))

    def post(self, request):
        school = self.get_school(request)
        uploaded = request.FILES.get("student_file")
        if school is None or uploaded is None:
            return HttpResponseForbidden("Select a school and upload a CSV, XLSX, or text-based PDF file.")
        try:
            rows = self._rows_from_upload(uploaded)
            if not rows:
                raise ValueError("The uploaded document contains no student rows.")
            headers = {str(key).strip().lower() for key in rows[0]}
            missing = self.required_columns - headers
            if missing:
                raise ValueError("Missing required columns: " + ", ".join(sorted(missing)))
            from django.utils.crypto import get_random_string
            created = updated = 0
            temporary_credentials = []
            with transaction.atomic():
                for line, raw in enumerate(rows, start=2):
                    row = {str(key).strip().lower(): (str(value).strip() if value is not None else "") for key, value in raw.items()}
                    admission_number = row.get("admission_number", "")
                    username = row.get("username", "")
                    class_name = row.get("class_name", "")
                    if not admission_number or not username or not class_name:
                        raise ValueError(f"Row {line}: username, admission_number, and class_name are required.")
                    class_queryset = Class.objects.filter(
                        school=school, name__iexact=class_name, is_active=True,
                    ).select_related("curriculum")
                    curriculum_key = row.get("curriculum_code", "") or row.get("curriculum", "")
                    if curriculum_key:
                        curriculum = Curriculum.objects.filter(school=school, is_active=True).filter(
                            Q(code__iexact=curriculum_key) | Q(name__iexact=curriculum_key)
                        ).first()
                        if curriculum is None:
                            raise ValueError(f"Row {line}: curriculum '{curriculum_key}' was not found in this school.")
                        class_queryset = class_queryset.filter(curriculum=curriculum)
                    matching_classes = list(class_queryset[:2])
                    if not matching_classes:
                        raise ValueError(f"Row {line}: class '{class_name}' was not found in this school.")
                    if len(matching_classes) > 1:
                        raise ValueError(f"Row {line}: class '{class_name}' is ambiguous; provide curriculum_code.")
                    class_group = matching_classes[0]
                    try:
                        admission_date = datetime.date.fromisoformat(row.get("admission_date", ""))
                    except ValueError as exc:
                        raise ValueError(f"Row {line}: admission_date must be YYYY-MM-DD.") from exc
                    gender_aliases = {"f": Student.Gender.FEMALE, "female": Student.Gender.FEMALE,
                                      "m": Student.Gender.MALE, "male": Student.Gender.MALE,
                                      "o": Student.Gender.OTHER, "other": Student.Gender.OTHER}
                    gender = gender_aliases.get(row.get("gender", "").casefold())
                    if gender is None:
                        raise ValueError(f"Row {line}: gender must be Female (F), Male (M), or Other (O).")
                    student = Student.objects.filter(school=school, admission_number=admission_number).select_related("user").first()
                    if student is None:
                        user = User.objects.filter(username=username).first()
                        if user and hasattr(user, "student_profile"):
                            raise ValueError(f"Row {line}: username already belongs to a student.")
                        if user is None:
                            temporary_password = get_random_string(16)
                            user = User.objects.create_user(username=username, password=temporary_password, role=User.Role.STUDENT, must_change_password=True)
                            temporary_credentials.append(f"{username}: {temporary_password}")
                        elif user.role != User.Role.STUDENT:
                            raise ValueError(f"Row {line}: username belongs to a non-student user.")
                        student = Student.objects.create(user=user, school=school, admission_number=admission_number, admission_date=admission_date, current_class=class_group, gender=gender)
                        created += 1
                    else:
                        updated += 1
                        student.current_class = class_group
                        student.admission_date = admission_date
                        student.gender = gender
                        student.save(update_fields=["current_class", "admission_date", "gender", "updated_at"])
                    user = student.user
                    user.first_name = row.get("first_name", "")
                    user.last_name = row.get("last_name", "")
                    user.email = row.get("email", "")
                    user.save(update_fields=["first_name", "last_name", "email", "updated_at"])
                    if row.get("status") in Student.Status.values:
                        student.status = row["status"]
                        student.save(update_fields=["status", "updated_at"])
                    parent_phone = row.get("parent_phone", "")
                    if parent_phone:
                        guardian = Guardian.objects.filter(school=school, phone_number=parent_phone).first()
                        if guardian is None:
                            guardian = Guardian.objects.create(
                                school=school,
                                first_name=row.get("parent_first_name", "Parent") or "Parent",
                                last_name=row.get("parent_last_name", "Guardian") or "Guardian",
                                relationship=row.get("parent_relationship", "Parent/Guardian") or "Parent/Guardian",
                                phone_number=parent_phone,
                            )
                        else:
                            guardian.first_name = row.get("parent_first_name", "") or guardian.first_name
                            guardian.last_name = row.get("parent_last_name", "") or guardian.last_name
                            guardian.relationship = row.get("parent_relationship", "") or guardian.relationship
                            guardian.save(update_fields=["first_name", "last_name", "relationship", "updated_at"])
                        StudentGuardian.objects.get_or_create(
                            student=student, guardian=guardian,
                            defaults={"is_primary_contact": True, "is_billing_contact": True},
                        )
                    ensure_current_term_invoice_for_student(
                        student=student, issued_by=request.user, request=request,
                    )
            if temporary_credentials:
                messages.success(request, "Temporary student credentials (share securely; each student must change password): " + " | ".join(temporary_credentials))
            return redirect("dashboard:academic_admin_students")
        except (ValueError, TypeError, KeyError) as exc:
            return HttpResponseForbidden(str(exc))


class PrincipalParentsView(AcademicAdminRequiredMixin, View):
    allowed_roles = [User.Role.MANAGER, User.Role.PRINCIPAL]
    template_name = "dashboard/academic_admin/parents.html"
    active_nav = "parents"

    def get(self, request):
        school = self.get_school(request)
        guardians = Guardian.objects.filter(school=school, is_active=True).prefetch_related("students__user", "students__current_class") if school else Guardian.objects.none()
        return render(request, self.template_name, {"school": school, "guardians": guardians, "active": self.active_nav})

    def post(self, request):
        school = self.get_school(request)
        guardian = get_object_or_404(Guardian, pk=request.POST.get("guardian_id"), school=school)
        guardian.first_name = request.POST.get("first_name", "").strip()
        guardian.last_name = request.POST.get("last_name", "").strip()
        guardian.relationship = request.POST.get("relationship", "").strip()
        guardian.phone_number = request.POST.get("phone_number", "").strip()
        guardian.email = request.POST.get("email", "").strip()
        guardian.save(update_fields=["first_name", "last_name", "relationship", "phone_number", "email", "updated_at"])
        return redirect("dashboard:principal_parents")


class PrincipalTimetableView(AcademicAdminRequiredMixin, View):
    template_name = "dashboard/academic_admin/timetable.html"
    active_nav = "timetable"
    allowed_roles = [User.Role.MANAGER, User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL]
    deputy_write_allowed = True

    def get_page_context(self, request):
        school = self.get_school(request)
        curricula = Curriculum.objects.filter(school=school, is_active=True).order_by("name") if school else Curriculum.objects.none()
        curriculum_id = request.GET.get("curriculum_id", "").strip()
        selected_curriculum = curricula.filter(pk=curriculum_id).first() if curriculum_id.isdigit() else curricula.first()
        terms = Term.objects.filter(academic_year__school=school).select_related(
            "academic_year",
        ).order_by("-academic_year__start_date", "term_number") if school else Term.objects.none()
        term_id = request.GET.get("term_id", "").strip()
        selected_term = terms.filter(pk=term_id).first() if term_id.isdigit() else None
        if selected_term is None and school:
            selected_term = terms.filter(
                academic_year__is_current=True, is_current=True,
            ).first() or terms.first()
        if selected_term:
            term_id = str(selected_term.pk)
        periods = Period.objects.filter(
            school=school,
        ).filter(
            Q(curriculum=selected_curriculum)
            | Q(timetable_slots__class_group__curriculum=selected_curriculum)
        ).annotate(slot_count=Count("timetable_slots")).distinct().order_by("order") if school and selected_curriculum else Period.objects.none()
        assignments = TeachingAssignment.objects.filter(
            class_subject__class_group__school=school, is_active=True
        ).select_related("teacher__user", "class_subject__class_group", "class_subject__subject", "term") if school else TeachingAssignment.objects.none()
        if selected_curriculum:
            assignments = assignments.filter(class_subject__class_group__curriculum=selected_curriculum)
            curriculum_id = str(selected_curriculum.pk)
        else:
            curriculum_id = ""
        if selected_term:
            assignments = assignments.filter(term=selected_term)
        if request.user.role in {User.Role.PRINCIPAL, User.Role.DEPUTY_PRINCIPAL}:
            assignments = assignments.filter(teacher__user__role=User.Role.TEACHER)
        class_subjects = ClassSubject.objects.filter(
            class_group__school=school, class_group__curriculum=selected_curriculum,
            class_group__is_active=True,
            is_active=True,
        ).select_related("class_group", "subject").annotate(
            scheduled_lessons=Count(
                "timetable_slots",
                filter=Q(timetable_slots__term=selected_term),
            )
        ).order_by(
            "class_group__level_order", "class_group__name", "subject__name",
        ) if school and selected_curriculum else ClassSubject.objects.none()
        slots = TimetableSlot.objects.filter(
            term=selected_term, term__academic_year__school=school,
        ).select_related("period", "class_group__curriculum", "teacher__user", "class_subject__subject", "teaching_assignment", "term") if school and selected_term else TimetableSlot.objects.none()
        # The period's curriculum is the authoritative timetable scope. Some
        # older class records predate curriculum links, but their lessons are
        # still tied to the correct curriculum-specific periods.
        curriculum_slots = slots.filter(
            Q(period__curriculum=selected_curriculum)
            | Q(class_group__curriculum=selected_curriculum)
        ).distinct() if selected_curriculum else TimetableSlot.objects.none()
        slots_by_period_day = {}
        for slot in curriculum_slots:
            slots_by_period_day.setdefault((slot.period_id, slot.day_of_week), []).append(slot)
        days = list(TimetableSlot.DayOfWeek.choices)
        preview_rows = []
        for period in periods:
            cells = [{
                "day": day_code,
                "slots": slots_by_period_day.get((period.pk, day_code), []),
                "activity": _timetable_period_display_name(period.name) if period.is_break and (
                    not period.days_of_week or day_code in period.days_of_week
                ) else "",
                "in_scope": not period.days_of_week or day_code in period.days_of_week,
            } for day_code, _ in days]
            preview_rows.append({
                "period": period,
                "period_display_name": _timetable_period_display_name(period.name),
                "merged_break_label": _merged_weekly_break_label(cells),
                "cells": cells,
            })
        rooms = Room.objects.filter(school=school, is_active=True) if school else Room.objects.none()
        return {
            "school": school, "periods": periods, "assignments": assignments,
            "class_subjects": class_subjects,
            "slots": slots, "rooms": rooms, "day_choices": TimetableSlot.DayOfWeek.choices,
            "curriculum_slot_count": curriculum_slots.count(),
            "curricula": curricula, "selected_curriculum": selected_curriculum,
            "selected_curriculum_id": curriculum_id,
            "terms": terms, "selected_term": selected_term, "selected_term_id": term_id,
            "preview_rows": preview_rows,
            "active": self.active_nav,
        }

    def get(self, request):
        return render(request, self.template_name, self.get_page_context(request))

    def post(self, request):
        school = self.get_school(request)
        action = request.POST.get("action")
        def redirect_to_timetable():
            url = reverse("dashboard:principal_timetable")
            query = {}
            posted_curriculum_id = request.POST.get("curriculum_id", "")
            if posted_curriculum_id.isdigit() and Curriculum.objects.filter(
                pk=posted_curriculum_id, school=school,
            ).exists():
                query["curriculum_id"] = posted_curriculum_id
            posted_term_id = request.POST.get("term_id", "")
            if posted_term_id.isdigit() and Term.objects.filter(
                pk=posted_term_id, academic_year__school=school,
            ).exists():
                query["term_id"] = posted_term_id
            return f"{url}?{urlencode(query)}" if query else url

        try:
            if action == "generate_curriculum_periods":
                curriculum = get_object_or_404(
                    Curriculum, pk=request.POST.get("curriculum_id"),
                    school=school, is_active=True,
                )
                if TimetableSlot.objects.filter(
                    Q(period__curriculum=curriculum)
                    | Q(class_group__curriculum=curriculum)
                ).exists():
                    messages.info(
                        request,
                        "The existing period layout was kept. Use Build timetable to refresh subject lesson slots.",
                    )
                else:
                    generate_curriculum_periods(curriculum=curriculum)
            elif action == "populate_subject_timetable":
                curriculum = get_object_or_404(
                    Curriculum, pk=request.POST.get("curriculum_id"),
                    school=school, is_active=True,
                )
                term = get_object_or_404(
                    Term, pk=request.POST.get("term_id"),
                    academic_year__school=school,
                )
                created_count = generate_subject_timetable(
                    curriculum=curriculum, term=term, created_by=request.user,
                    request=request,
                )
                requested_count = ClassSubject.objects.filter(
                    class_group__curriculum=curriculum,
                    class_group__is_active=True,
                    is_active=True,
                    weekly_lessons__gt=0,
                ).aggregate(total=Sum("weekly_lessons"))["total"] or 0
                if created_count < requested_count:
                    messages.warning(
                        request,
                        f"Placed {created_count} of {requested_count} configured weekly lesson slots "
                        "without overlapping class or teacher timetables. All classes have one subject per period. "
                        "Update lesson counts or timetable availability, then rebuild to place the remainder.",
                    )
                else:
                    messages.success(
                        request,
                        f"Timetable populated with all {created_count} configured subject lesson slots.",
                    )
            elif action == "delete_period":
                period = get_object_or_404(
                    Period, pk=request.POST.get("period_id"), school=school,
                    curriculum_id=request.POST.get("curriculum_id"),
                )
                if period.timetable_slots.exists():
                    raise ValueError("This period has scheduled lessons. Remove or reschedule them before deleting it.")
                period.delete()
            elif action == "delete_slot":
                slot = get_object_or_404(
                    TimetableSlot.objects.select_related("class_group", "teacher__user", "period"),
                    pk=request.POST.get("slot_id"), term__academic_year__school=school,
                )
                description = str(slot)
                slot_id = slot.pk
                slot.delete()
                log_audit(
                    actor=request.user, action=AuditLog.Action.DELETE, request=request,
                    target_model="TimetableSlot", target_object_id=slot_id,
                    description=f"Removed timetable slot: {description}",
                )
            elif action == "add_slot":
                curriculum_id = request.POST.get("curriculum_id", "").strip()
                class_subject = get_object_or_404(
                    ClassSubject.objects.select_related("class_group"),
                    pk=request.POST.get("class_subject_id"),
                    class_group__school=school, is_active=True,
                )
                term = get_object_or_404(Term, pk=request.POST.get("term_id"), academic_year__school=school)
                if not curriculum_id or str(class_subject.class_group.curriculum_id) != curriculum_id:
                    raise ValueError("Select the curriculum that owns this class subject.")
                period = get_object_or_404(
                    Period, pk=request.POST.get("period_id"), school=school,
                    curriculum_id=curriculum_id, is_break=False,
                )
                room = Room.objects.filter(pk=request.POST.get("room_id"), school=school).first() if request.POST.get("room_id") else None
                if request.POST.get("room_id") and room is None:
                    raise ValueError("Select a room belonging to this school.")
                assignment = TeachingAssignment.objects.filter(
                    class_subject=class_subject, term=term, is_active=True,
                ).select_related("teacher").first()
                create_timetable_slot(
                    teaching_assignment=assignment, class_subject=class_subject,
                    term=term, period=period, room=room,
                    day_of_week=request.POST.get("day_of_week"),
                    created_by=request.user, request=request,
                )
            else:
                raise ValueError("Unsupported timetable action.")
        except IntegrityError as exc:
            messages.warning(request, "That timetable slot conflicts with an existing class, teacher, or room booking. The timetable page is unchanged.")
            return redirect(redirect_to_timetable())
        except (ValueError, TypeError) as exc:
            messages.warning(request, str(exc))
            return redirect(redirect_to_timetable())
        return redirect(redirect_to_timetable())


class PrincipalTimetablePDFView(PrincipalTimetableView):
    http_method_names = ["get", "head", "options"]

    def get(self, request):
        context = self.get_page_context(request)
        curriculum = context.get("selected_curriculum")
        term = context.get("selected_term")
        title = "School Timetable"
        if curriculum:
            title += f" — {curriculum.name}"
        if term:
            title += f" — {term.academic_year.name} {term.name}"
        return _timetable_pdf_response(
            request, context=context,
            filename=f"school_timetable_{curriculum.code if curriculum else 'all'}_{term.name if term else 'all-terms'}",
            title=title,
            timetable_kind="curriculum",
        )


class AcademicAdminStudentDetailView(AcademicAdminRequiredMixin, View):
    """Spec §7 'Student profiles', 'Guardian information', 'Academic
    history', 'Student status', 'Student documents'."""

    template_name = "dashboard/academic_admin/student_detail.html"
    active_nav = "students"
    allowed_roles = [User.Role.MANAGER, User.Role.PRINCIPAL]

    def get(self, request, student_id):
        school = self.get_school(request)
        student = get_object_or_404(
            Student.objects.select_related("user", "current_class", "current_stream"),
            pk=student_id, school=school,
        )
        guardians = StudentGuardian.objects.filter(student=student).select_related("guardian")
        enrollments = Enrollment.objects.filter(student=student).select_related(
            "class_subject__subject", "academic_year"
        )
        current_fee_structures = FeeStructure.objects.filter(
            school=school, academic_year__is_current=True, is_active=True,
        ).filter(Q(class_groups=student.current_class) | Q(class_group=student.current_class)).distinct()
        transport_routes = FeeStructureTransport.objects.filter(
            structure__in=current_fee_structures
        ).values_list("route_name", flat=True).distinct().order_by("route_name")
        return render(request, self.template_name, {
            "student": student, "active": self.active_nav,
            "guardians": guardians, "enrollments": enrollments,
            "classes": Class.objects.filter(school=school, is_active=True).select_related("curriculum").order_by("curriculum__name", "level_order", "name"),
            "curricula": Curriculum.objects.filter(school=school, is_active=True).order_by("name"),
            "status_choices": Student.Status.choices,
            "gender_choices": Student.Gender.choices,
            "transport_routes": transport_routes,
        })

    def post(self, request, student_id):
        if request.user.role == User.Role.DEPUTY_PRINCIPAL:
            return HttpResponseForbidden("Deputy Principals cannot change student status.")
        school = self.get_school(request)
        student = get_object_or_404(Student, pk=student_id, school=school)
        if request.POST.get("action") == "update_class":
            class_id = request.POST.get("current_class_id", "").strip()
            curriculum_id = request.POST.get("curriculum_id", "").strip()
            if class_id:
                class_group = get_object_or_404(
                    Class.objects.select_related("curriculum"), pk=class_id,
                    school=school, is_active=True, curriculum_id=curriculum_id,
                )
                student.current_class = class_group
                student.current_stream = None
                student.save(update_fields=["current_class", "current_stream", "updated_at"])
                ensure_current_term_invoice_for_student(
                    student=student, issued_by=request.user, request=request,
                )
            elif curriculum_id:
                return HttpResponseForbidden("Choose a class within the selected curriculum.")
            else:
                student.current_class = None
                student.current_stream = None
                student.save(update_fields=["current_class", "current_stream", "updated_at"])
            return redirect("dashboard:academic_admin_student_detail", student_id=student.pk)
        if request.POST.get("action") == "update_photo":
            try:
                photo = validate_upload(
                    request.FILES.get("photo"), validate_image_content, 5,
                )
            except ValidationError as exc:
                return HttpResponseForbidden(str(exc))
            if photo is None:
                return HttpResponseForbidden("Choose a passport photo to upload.")
            student.photo = photo
            student.save(update_fields=["photo", "updated_at"])
            log_audit(
                actor=request.user, action=AuditLog.Action.UPDATE, request=request,
                target_model="Student", target_object_id=student.pk,
                description=f"Updated passport photo for {student}",
            )
            return redirect("dashboard:academic_admin_student_detail", student_id=student.pk)
        if request.POST.get("action") == "update_gender":
            gender = request.POST.get("gender", "")
            if gender not in Student.Gender.values:
                return HttpResponseForbidden("Select Male, Female, or Other for student gender.")
            student.gender = gender
            student.save(update_fields=["gender", "updated_at"])
            log_audit(
                actor=request.user, action=AuditLog.Action.UPDATE, request=request,
                target_model="Student", target_object_id=student.pk,
                description=f"Updated gender for {student}",
            )
            return redirect("dashboard:academic_admin_student_detail", student_id=student.pk)
        if request.POST.get("action") == "update_transport":
            transport_option = request.POST.get("transport_option", "NONE")
            transport_period = request.POST.get("transport_period", "NONE")
            transport_route = request.POST.get("transport_route", "").strip()
            if transport_option not in {"NONE", "ONE_WAY", "TWO_WAY"}:
                return HttpResponseForbidden("Select a valid transport option.")
            if transport_period not in {"NONE", "MORNING", "EVENING", "BOTH"}:
                return HttpResponseForbidden("Select a valid transport period.")
            if transport_option == "NONE":
                transport_period, transport_route = "NONE", ""
            elif not transport_route:
                return HttpResponseForbidden("Select a transport route.")
            else:
                current_fee_structures = FeeStructure.objects.filter(
                    school=school, academic_year__is_current=True, is_active=True,
                ).filter(Q(class_groups=student.current_class) | Q(class_group=student.current_class))
                if not FeeStructureTransport.objects.filter(
                    structure__in=current_fee_structures, route_name__iexact=transport_route,
                ).exists():
                    return HttpResponseForbidden("Select a route configured for the student's class.")
            student.transport_option = transport_option
            student.transport_period = transport_period
            student.transport_route = transport_route
            student.takes_coding_robotics = request.POST.get("takes_coding_robotics") == "on"
            student.save(update_fields=[
                "transport_option", "transport_period", "transport_route",
                "takes_coding_robotics", "updated_at",
            ])
            log_audit(
                actor=request.user, action=AuditLog.Action.UPDATE, request=request,
                target_model="Student", target_object_id=student.pk,
                description=f"Updated optional finance selections for {student}",
            )
            return redirect("dashboard:academic_admin_student_detail", student_id=student.pk)
        try:
            change_student_status(
                student=student, new_status=request.POST.get("status"),
                changed_by=request.user, reason=request.POST.get("reason", ""),
                request=request,
            )
        except ValueError as exc:
            return HttpResponseForbidden(str(exc))
        return redirect("dashboard:academic_admin_student_detail", student_id=student.pk)


class AcademicAdminResultsApprovalView(AcademicAdminRequiredMixin, TemplateView):
    """Spec §7/§14: the Academic Admin review/verify/approve/publish
    steps in the result-processing workflow. Reuses
    services.transition_assessment_workflow() (Phase 8, already tested —
    including the 'a teacher can't approve their own results' rule)."""

    template_name = "dashboard/academic_admin/results_approval.html"
    active_nav = "results"
    allowed_roles = [User.Role.MANAGER, User.Role.PRINCIPAL]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        pending_statuses = [
            Assessment.WorkflowStatus.SUBMITTED, Assessment.WorkflowStatus.REVIEWED,
            Assessment.WorkflowStatus.VERIFIED,
        ]
        assessments = Assessment.objects.filter(
            class_subject__class_group__school=school, workflow_status__in=pending_statuses
        ).select_related(
            "class_subject__class_group", "class_subject__subject", "term"
        ).order_by("workflow_status") if school else []
        context.update({"school": school, "assessments": assessments})
        return context

    def post(self, request):
        school = self.get_school(request)
        assessment = get_object_or_404(
            Assessment, pk=request.POST.get("assessment_id"),
            class_subject__class_group__school=school,
        )
        action = request.POST.get("action")
        next_status_map = {
            "review": Assessment.WorkflowStatus.REVIEWED,
            "verify": Assessment.WorkflowStatus.VERIFIED,
            "approve": Assessment.WorkflowStatus.APPROVED,
            "publish": Assessment.WorkflowStatus.PUBLISHED,
            "reject": Assessment.WorkflowStatus.DRAFT,
        }
        to_status = next_status_map.get(action)
        if to_status is None:
            return HttpResponseForbidden("Unknown action.")
        try:
            transition_assessment_workflow(
                assessment=assessment, to_status=to_status, actor=request.user,
                request=request,
            )
        except (ValueError, PermissionError) as exc:
            return HttpResponseForbidden(str(exc))
        return redirect("dashboard:academic_admin_results_approval")


class AcademicAdminAttendanceCorrectionView(AcademicAdminRequiredMixin, TemplateView):
    """Spec §7/§11: 'Academic Admin can... correct attendance with
    appropriate permissions.' Reuses services.correct_attendance_record()
    (Phase 6, already tested — including the full audit-log trail)."""

    template_name = "dashboard/academic_admin/attendance_correction.html"
    allowed_roles = [User.Role.MANAGER, User.Role.PRINCIPAL]
    active_nav = "attendance"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        school = self.get_school(self.request)
        target_date = self.request.GET.get("date") or datetime.date.today().isoformat()

        records = AttendanceRecord.objects.filter(
            session__class_subject__class_group__school=school, session__date=target_date,
        ).select_related(
            "student__user", "session__class_subject__subject", "session__class_subject__class_group",
        ) if school else AttendanceRecord.objects.none()

        context.update({
            "school": school, "records": records, "target_date": target_date,
            "status_choices": AttendanceRecord.Status.choices,
        })
        return context

    def post(self, request):
        school = self.get_school(request)
        record = get_object_or_404(
            AttendanceRecord, pk=request.POST.get("record_id"),
            session__class_subject__class_group__school=school,
        )
        correct_attendance_record(
            record=record, new_status=request.POST.get("status"),
            corrected_by=request.user, request=request,
            new_notes=request.POST.get("notes", ""),
        )
        return redirect(
            f"{reverse('dashboard:academic_admin_attendance_correction')}"
            f"?date={record.session.date.isoformat()}"
        )
