from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from analytics.models import ProjectActivityLog
from projects.models import Project, ProjectMember
from tasks.models import Task

User = get_user_model()


class AnalyticsAPITests(APITestCase):

    def setUp(self):
        # Ізолюємо тести від Celery/Redis при створенні задач
        patch('notifications.signals.send_email_async.delay').start()
        patch('notifications.signals.create_notification_async.delay').start()
        self.addCleanup(patch.stopall)

        self.dev = User.objects.create_user(
            username='dev_user',
            email='dev@test.com',
            password='123',
            first_name='Ivan',
            last_name='Dev',
        )
        self.qa = User.objects.create_user(
            username='qa_user',
            email='qa@test.com',
            password='123',
            first_name='Olena',
            last_name='QA',
        )
        self.stranger = User.objects.create_user(
            username='stranger_user',
            email='stranger@test.com',
            password='123',
            first_name='Max',
            last_name='Stranger',
        )

        self.project = Project.objects.create(
            name="Analytics Project",
            key="ANL",
            owner=self.dev,
        )
        ProjectMember.objects.create(
            project=self.project, user=self.dev, role=ProjectMember.ROLE_OWNER
        )
        ProjectMember.objects.create(
            project=self.project, user=self.qa, role=ProjectMember.ROLE_MEMBER
        )

        now = timezone.now()

        # 1. Прострочена критична задача в статусі To Do (активна)
        self.task_overdue = Task.objects.create(
            project=self.project,
            title="Overdue Critical Task",
            status=Task.STATUS_TODO,
            priority=Task.PRIORITY_CRITICAL,
            reporter=self.dev,
            assignee=self.dev,
            due_date=now - timedelta(days=2),
        )
        # 2. Активна задача з майбутнім дедлайном (не прострочена)
        self.task_in_progress = Task.objects.create(
            project=self.project,
            title="Active Future Task",
            status=Task.STATUS_IN_PROGRESS,
            priority=Task.PRIORITY_MEDIUM,
            reporter=self.dev,
            assignee=self.dev,
            due_date=now + timedelta(days=3),
        )
        # 3. Завершена задача з минулим дедлайном (НЕ має рахуватися простроченою чи активною)
        self.task_done_past = Task.objects.create(
            project=self.project,
            title="Done Past Task",
            status=Task.STATUS_DONE,
            priority=Task.PRIORITY_LOW,
            reporter=self.dev,
            assignee=self.dev,
            due_date=now - timedelta(days=5),
        )
        # 4. Завершена задача на QA (QA не має потрапити в team_workload)
        self.task_done_qa = Task.objects.create(
            project=self.project,
            title="Done QA Task",
            status=Task.STATUS_DONE,
            priority=Task.PRIORITY_MEDIUM,
            reporter=self.dev,
            assignee=self.qa,
        )

    def test_tc_api_009_dashboard_kpi_accuracy(self):
        """TC-API-009: Точність KPI — прогрес %, прострочені задачі, team_workload без done."""
        url = f'/api/v1/analytics/dashboard/{self.project.id}/'
        self.client.force_authenticate(user=self.dev)
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        health = response.data['project_health']
        self.assertEqual(health['total_tasks'], 4)
        self.assertEqual(health['progress_percent'], 50.0)
        self.assertEqual(health['overdue_tasks'], 1)
        self.assertEqual(health['critical_tasks'], 1)

        # Розподіл за статусами
        status_dist = {
            row['status']: row['count']
            for row in response.data['charts']['status_distribution']
        }
        self.assertEqual(status_dist, {'to_do': 1, 'in_progress': 1, 'done': 2})

        # Завантаженість команди: тільки активні (не done) задачі
        workload = list(response.data['charts']['team_workload'])
        self.assertEqual(len(workload), 1)
        self.assertEqual(workload[0]['assignee__id'], self.dev.id)
        self.assertEqual(workload[0]['active_tasks'], 2)

    def test_stranger_cannot_access_dashboard_or_logs(self):
        """Анти-IDOR: Сторонній користувач отримує 403 на дашборд і порожній список логів."""
        self.client.force_authenticate(user=self.stranger)

        # 1. Дашборд -> 403 Forbidden
        dashboard_resp = self.client.get(f'/api/v1/analytics/dashboard/{self.project.id}/')
        self.assertEqual(dashboard_resp.status_code, status.HTTP_403_FORBIDDEN)

        # 2. Логи активності -> 200 OK із порожнім results (фільтрація в get_queryset)
        logs_resp = self.client.get(f'/api/v1/analytics/logs/{self.project.id}/')
        self.assertEqual(logs_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(logs_resp.data['results']), 0)

    def test_tc_api_010_activity_log_signals(self):
        """TC-API-010: Створення задачі через API автоматично генерує запис в Activity Log."""
        self.client.force_authenticate(user=self.dev)

        create_resp = self.client.post(
            '/api/v1/tasks/',
            {
                "project": self.project.id,
                "title": "Task for Log Test",
                "status": Task.STATUS_TODO,
            },
        )
        self.assertEqual(create_resp.status_code, status.HTTP_201_CREATED)

        logs_resp = self.client.get(f'/api/v1/analytics/logs/{self.project.id}/')
        self.assertEqual(logs_resp.status_code, status.HTTP_200_OK)

        logs = logs_resp.data.get('results', [])
        matching = [
            log for log in logs
            if log['action_type'] == ProjectActivityLog.ACTION_CREATED
            and log['target'] == "Task: Task for Log Test"
        ]
        self.assertEqual(len(matching), 1)

    def test_activity_logs_cursor_pagination(self):
        """Курсорна пагінація логів активності: 20 записів на першій сторінці + валідний next."""
        # У setUp вже створилися 4 логи через post_save сигнал задач, додаємо ще 21 -> 25
        for i in range(21):
            ProjectActivityLog.objects.create(
                project=self.project,
                actor=self.dev,
                action_type=ProjectActivityLog.ACTION_UPDATED,
                target=f"Task: Bulk Log #{i}",
            )

        self.client.force_authenticate(user=self.dev)
        page1 = self.client.get(f'/api/v1/analytics/logs/{self.project.id}/')
        self.assertEqual(page1.status_code, status.HTTP_200_OK)
        self.assertEqual(len(page1.data['results']), 20)
        self.assertIsNotNone(page1.data['next'])
        self.assertIsNone(page1.data['previous'])
        self.assertIn('cursor=', page1.data['next'])

        page2 = self.client.get(page1.data['next'])
        self.assertEqual(page2.status_code, status.HTTP_200_OK)
        self.assertEqual(len(page2.data['results']), 5)
        self.assertIsNone(page2.data['next'])

        page1_ids = {item['id'] for item in page1.data['results']}
        page2_ids = {item['id'] for item in page2.data['results']}
        self.assertEqual(len(page1_ids & page2_ids), 0)
