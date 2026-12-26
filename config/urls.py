from django.contrib import admin
from django.conf import settings
from django.urls import path, include
from rest_framework.routers import DefaultRouter

from config.health import liveness, readiness

from apps.jobs.views import JobViewSet, ArchivedJobViewSet
from apps.applications.views import ApplicationViewSet, CommunicationTemplateViewSet
from apps.resumes.views import ApplicantResumeViewSet, ResumeViewSet
from apps.notifications.views import NotificationViewSet
from apps.accounts.views import LoginView, MeView, LogoutView
from apps.accounts.staff_invitations import AcceptStaffInvitationView
from apps.companies.management_views import CompanyManagementViewSet, StaffManagementViewSet
from apps.companies.views import CompanyTeamView
from apps.monitoring.views import (
    MonitoringAgentReportView,
    MonitoringFailedWorkRetryView,
    MonitoringFailedWorkView,
    MonitoringOverviewView,
    MonitoringSecurityEventsView,
    MonitoringTimeseriesView,
)

router = DefaultRouter()
router.register(r'jobs', JobViewSet, basename='job')
router.register(r'archived-jobs', ArchivedJobViewSet, basename='archived-job')
router.register(r'applications', ApplicationViewSet, basename='application')
router.register(r'communication-templates', CommunicationTemplateViewSet, basename='communication-template')
router.register(r'resumes', ResumeViewSet, basename='resume')
router.register(r'profile/resumes', ApplicantResumeViewSet, basename='profile-resume')
router.register(r'notifications', NotificationViewSet, basename='notification')
router.register(r'platform/companies', CompanyManagementViewSet, basename='platform-company')
router.register(r'platform/staff', StaffManagementViewSet, basename='platform-staff')

urlpatterns = [
    path('api/health/', liveness, name='health_check'),
    path('api/live/', liveness, name='liveness'),
    path('api/ready/', readiness, name='readiness'),
    path('api/auth/login/', LoginView.as_view(), name='auth_login'),
    path('api/auth/me/', MeView.as_view(), name='auth_me'),
    path('api/auth/staff-invitation/accept/', AcceptStaffInvitationView.as_view(), name='accept-staff-invitation'),
    path('api/auth/logout/', LogoutView.as_view(), name='auth_logout'),
    path('api/companies/team/', CompanyTeamView.as_view(), name='company-team'),
    path('api/platform/monitoring/overview/', MonitoringOverviewView.as_view(), name='monitoring-overview'),
    path('api/platform/monitoring/timeseries/', MonitoringTimeseriesView.as_view(), name='monitoring-timeseries'),
    path('api/platform/monitoring/failed-work/', MonitoringFailedWorkView.as_view(), name='monitoring-failed-work'),
    path('api/platform/monitoring/failed-work/<int:pk>/retry/', MonitoringFailedWorkRetryView.as_view(), name='monitoring-failed-work-retry'),
    path('api/platform/monitoring/security-events/', MonitoringSecurityEventsView.as_view(), name='monitoring-security-events'),
    path('api/platform/monitoring/agent/report/', MonitoringAgentReportView.as_view(), name='monitoring-agent-report'),
    path('api/', include(router.urls)),
]

if settings.ENABLE_DJANGO_ADMIN:
    urlpatterns.append(path('admin/', admin.site.urls))
