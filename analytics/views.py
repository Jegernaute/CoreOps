from rest_framework import viewsets, permissions, views, response
from django.db.models import Count, Q
from django.utils import timezone
from .models import ProjectActivityLog
from .serializers import ActivityLogSerializer 
from tasks.models import Task
from projects.models import Project
from rest_framework import generics
from Core.pagination import CoreCursorPagination

class ProjectDashboardView(views.APIView):
    """
    GET /analytics/dashboard/{project_id}/
    Повертає повну статистику для дашборду менеджера.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, project_id):
        user = request.user

        # 1. Перевіряє доступ (адмін, власник або учасник проєкту)
        if user.is_staff or user.is_superuser:
            if not Project.objects.filter(id=project_id).exists():
                return response.Response({"error": "Not found"}, status=404)
        else:
            has_access = Project.objects.filter(
                id=project_id
            ).filter(
                Q(owner=user) | Q(members__user=user)
            ).exists()
            if not has_access:
                return response.Response({"error": "Forbidden"}, status=403)

        # 2. Збирає дані
        tasks = Task.objects.filter(project_id=project_id)
        # --- Аналіз завантаженості (Workload) ---
        # Рахує тільки активні задачі (не Done) для кожного виконавця
        workload = tasks.exclude(status='done').values(
            'assignee__id',
            'assignee__email',
            'assignee__first_name',
            'assignee__last_name'
        ).annotate(
            active_tasks=Count('id')
        ).order_by('-active_tasks')
        total_tasks = tasks.count()
        completed_tasks = tasks.filter(status=Task.STATUS_DONE).count()

        # Completion Rate (Прогрес)
        progress = round((completed_tasks / total_tasks * 100), 1) if total_tasks > 0 else 0

        # Розподіл по статусах (Pie Chart)
        # Поверне: [{'status': 'to_do', 'count': 5}, {'status': 'done', 'count': 2}]
        status_distribution = tasks.values('status').annotate(count=Count('id'))

        # KPI ("Пульс")
        overdue_count = tasks.filter(
            due_date__lt=timezone.now(),
            status__in=[Task.STATUS_TODO, Task.STATUS_IN_PROGRESS]
        ).count()

        critical_count = tasks.filter(priority='critical').count()

        data = {
            "project_health": {
                "total_tasks": total_tasks,
                "progress_percent": progress,
                "overdue_tasks": overdue_count,
                "critical_tasks": critical_count
            },
            "charts": {
                "status_distribution": status_distribution,
                "team_workload": workload
            }
        }
        return response.Response(data)

class ActivityLogCursorPagination(CoreCursorPagination):
    """Пагінація для логів активності за полем timestamp."""
    ordering = '-timestamp'

class ProjectActivityLogView(generics.ListAPIView):
    """
    GET /api/v1/analytics/logs/{project_id}/
    Повертає історію дій у проєкті (пагіновану).
    """
    serializer_class = ActivityLogSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = ActivityLogCursorPagination

    def get_queryset(self):
        project_id = self.kwargs['project_id']
        user = self.request.user

        # 1. Якщо це адмін - віддає всі логи цього проєкту
        if user.is_staff or user.is_superuser:
            return ProjectActivityLog.objects.filter(project_id=project_id)

        # 2. Якщо це звичайний юзер - перевіряє чи є він учасником або власником
        return ProjectActivityLog.objects.filter(
            project_id=project_id
        ).filter(
            Q(project__members__user=user) | Q(project__owner=user)
        ).distinct()