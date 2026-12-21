from unittest.mock import patch

from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from planning.models import Sprint
from projects.models import Project, ProjectMember
from tasks.models import Task

User = get_user_model()


class PlanningAPITests(APITestCase):

    def setUp(self):
        # Ізолюємо тести від Celery/Redis при створенні задач
        patch('notifications.signals.send_email_async.delay').start()
        patch('notifications.signals.create_notification_async.delay').start()
        self.addCleanup(patch.stopall)

        # Двоє власників різних проєктів
        self.boss_a = User.objects.create_user(
            username='boss_a', email='boss_a@test.com', password='123'
        )
        self.boss_b = User.objects.create_user(
            username='boss_b', email='boss_b@test.com', password='123'
        )

        # Проєкт А (для boss_a)
        self.project_a = Project.objects.create(name="Project A", key="PRA", owner=self.boss_a)
        ProjectMember.objects.create(
            project=self.project_a, user=self.boss_a, role=ProjectMember.ROLE_OWNER
        )

        # Проєкт Б (для boss_b)
        self.project_b = Project.objects.create(name="Project B", key="PRB", owner=self.boss_b)
        ProjectMember.objects.create(
            project=self.project_b, user=self.boss_b, role=ProjectMember.ROLE_OWNER
        )

        # Валідний спринт у Проєкті Б
        self.sprint_b = Sprint.objects.create(
            project=self.project_b,
            name="Sprint B",
            start_date="2026-03-01",
            end_date="2026-03-15",
        )

    def test_tc_api_005_sprint_date_validation(self):
        """TC-API-005: Валідація часових рамок спринта (кінець не може бути раніше початку)."""
        url = '/api/v1/planning/'
        self.client.force_authenticate(user=self.boss_a)

        data = {
            "project": self.project_a.id,
            "name": "Invalid Sprint",
            "start_date": "2026-03-20",
            "end_date": "2026-03-10",
        }
        response = self.client.post(url, data)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_tc_api_013_sprint_filtering_isolation(self):
        """TC-API-013: Фільтрація спринтів за чужим проєктом повертає порожній список."""
        url = f'/api/v1/planning/?project={self.project_b.id}'
        self.client.force_authenticate(user=self.boss_a)
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data['results']), 0)

    def test_cannot_start_second_active_sprint_in_same_project(self):
        """Scrum-правило: заборона запуску другого активного спринта в одному проєкті (400)."""
        sprint_1 = Sprint.objects.create(
            project=self.project_a,
            name="Sprint 1",
            start_date="2026-03-01",
            end_date="2026-03-14",
        )
        sprint_2 = Sprint.objects.create(
            project=self.project_a,
            name="Sprint 2",
            start_date="2026-03-15",
            end_date="2026-03-28",
        )

        self.client.force_authenticate(user=self.boss_a)

        # 1. Перший спринт запускається успішно -> 200
        start_1 = self.client.post(f'/api/v1/planning/{sprint_1.id}/start/')
        self.assertEqual(start_1.status_code, status.HTTP_200_OK)
        sprint_1.refresh_from_db()
        self.assertEqual(sprint_1.status, 'active')

        # 2. Запуск другого активного спринта в тому ж проєкті -> 400
        start_2 = self.client.post(f'/api/v1/planning/{sprint_2.id}/start/')
        self.assertEqual(start_2.status_code, status.HTTP_400_BAD_REQUEST)
        sprint_2.refresh_from_db()
        self.assertEqual(sprint_2.status, 'planned')

        # 3. У чужому проєкті запуск свого активного спринта не блокується -> 200
        self.client.force_authenticate(user=self.boss_b)
        start_b = self.client.post(f'/api/v1/planning/{self.sprint_b.id}/start/')
        self.assertEqual(start_b.status_code, status.HTTP_200_OK)

    def test_complete_sprint_moves_unfinished_tasks_to_backlog_preserving_done(self):
        """Завершення спринта без цільового спринта переносить незавершені задачі в Backlog, не чіпаючи done."""
        sprint = Sprint.objects.create(
            project=self.project_a,
            name="Active Sprint",
            start_date="2026-03-01",
            end_date="2026-03-14",
            status='active',
        )
        task_todo = Task.objects.create(
            project=self.project_a,
            sprint=sprint,
            reporter=self.boss_a,
            title="Unfinished To Do",
            status=Task.STATUS_TODO,
        )
        task_in_progress = Task.objects.create(
            project=self.project_a,
            sprint=sprint,
            reporter=self.boss_a,
            title="Unfinished In Progress",
            status=Task.STATUS_IN_PROGRESS,
        )
        task_done = Task.objects.create(
            project=self.project_a,
            sprint=sprint,
            reporter=self.boss_a,
            title="Completed Task",
            status=Task.STATUS_DONE,
        )

        self.client.force_authenticate(user=self.boss_a)
        response = self.client.post(f'/api/v1/planning/{sprint.id}/complete/', {})

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        sprint.refresh_from_db()
        task_todo.refresh_from_db()
        task_in_progress.refresh_from_db()
        task_done.refresh_from_db()

        self.assertEqual(sprint.status, 'completed')
        self.assertIsNotNone(sprint.actual_end_date)
        self.assertIsNone(task_todo.sprint)
        self.assertIsNone(task_in_progress.sprint)
        self.assertEqual(task_done.sprint, sprint)

    def test_complete_sprint_moves_unfinished_to_next_sprint_and_blocks_foreign_sprint(self):
        """Завершення спринта переносить незавершені задачі в наступний спринт і блокує чужі проєкти."""
        current_sprint = Sprint.objects.create(
            project=self.project_a,
            name="Sprint 1",
            start_date="2026-03-01",
            end_date="2026-03-14",
            status='active',
        )
        next_sprint = Sprint.objects.create(
            project=self.project_a,
            name="Sprint 2",
            start_date="2026-03-15",
            end_date="2026-03-28",
            status='planned',
        )

        unfinished_task = Task.objects.create(
            project=self.project_a,
            sprint=current_sprint,
            reporter=self.boss_a,
            title="Carry Over Task",
            status=Task.STATUS_IN_PROGRESS,
        )
        done_task = Task.objects.create(
            project=self.project_a,
            sprint=current_sprint,
            reporter=self.boss_a,
            title="Finished Task",
            status=Task.STATUS_DONE,
        )

        self.client.force_authenticate(user=self.boss_a)
        complete_url = f'/api/v1/planning/{current_sprint.id}/complete/'

        # 1. Спроба перенести задачі у спринт чужого проєкту -> 400
        foreign_resp = self.client.post(complete_url, {"move_to_sprint_id": self.sprint_b.id})
        self.assertEqual(foreign_resp.status_code, status.HTTP_400_BAD_REQUEST)
        current_sprint.refresh_from_db()
        self.assertEqual(current_sprint.status, 'active')

        # 2. Перенесення у наступний спринт свого проєкту -> 200
        ok_resp = self.client.post(complete_url, {"move_to_sprint_id": next_sprint.id})
        self.assertEqual(ok_resp.status_code, status.HTTP_200_OK)

        current_sprint.refresh_from_db()
        unfinished_task.refresh_from_db()
        done_task.refresh_from_db()

        self.assertEqual(current_sprint.status, 'completed')
        self.assertIsNotNone(current_sprint.actual_end_date)
        self.assertEqual(unfinished_task.sprint, next_sprint)
        self.assertEqual(done_task.sprint, current_sprint)
