import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from rest_framework import status
from rest_framework.test import APITestCase

from projects.models import Project, ProjectMember
from tasks.models import Task
from users.models import Invitation

User = get_user_model()


class UserAPITests(APITestCase):

    def setUp(self):
        """Підготовка даних і скидання кешу throttling перед кожним тестом."""
        cache.clear()

        self.member = User.objects.create_user(
            username='member_user',
            email='member@test.com',
            password='strongpassword123',
            first_name='Ivan',
            last_name='Member',
            global_role=User.ROLE_USER,
        )

        self.admin = User.objects.create_superuser(
            username='admin_user',
            email='admin@test.com',
            password='adminpassword123',
            first_name='Super',
            last_name='Admin',
            global_role=User.ROLE_ADMIN,
        )

    def test_tc_api_001_register_without_token(self):
        """TC-API-001: Спроба реєстрації без інвайт-токена."""
        url = '/api/v1/users/register/'
        data = {
            "password": "strongpassword123",
            "first_name": "Іван",
            "last_name": "Тест",
        }
        response = self.client.post(url, data)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('token', response.data)

    @patch('notifications.signals.send_email_async.delay')
    def test_register_with_valid_invite_and_prevent_reuse(self, mock_send_email):
        """Успішна реєстрація за UUID-інвайтом (201) та відмова при повторному використанні (400)."""
        # 1. Адмін створює інвайт через API
        self.client.force_authenticate(user=self.admin)
        invite_resp = self.client.post(
            '/api/v1/users/invite/',
            {"email": "newdev@test.com"},
        )
        self.assertEqual(invite_resp.status_code, status.HTTP_201_CREATED)
        token = invite_resp.data['token']
        mock_send_email.assert_called_once()

        # 2. Новий користувач реєструється за валідним токеном
        self.client.force_authenticate(user=None)
        register_payload = {
            "token": token,
            "password": "newstrongpassword123",
            "first_name": "Олена",
            "last_name": "Коваленко",
        }
        reg_resp = self.client.post('/api/v1/users/register/', register_payload)
        self.assertEqual(reg_resp.status_code, status.HTTP_201_CREATED)

        # Перевірка створення юзера та позначення інвайту використаним
        self.assertTrue(User.objects.filter(email="newdev@test.com", is_active=True).exists())
        invite = Invitation.objects.get(token=token)
        self.assertTrue(invite.is_used)

        # 3. Повторна спроба використати той самий токен -> 400
        reuse_resp = self.client.post('/api/v1/users/register/', register_payload)
        self.assertEqual(reuse_resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_register_with_fake_token_fails(self):
        """Реєстрація за неіснуючим UUID-токеном відхиляється (400)."""
        users_before = User.objects.count()
        response = self.client.post(
            '/api/v1/users/register/',
            {
                "token": str(uuid.uuid4()),
                "password": "strongpassword123",
                "first_name": "Фейк",
                "last_name": "Юзер",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(User.objects.count(), users_before)

    @patch('notifications.signals.create_notification_async.delay')
    @patch('notifications.signals.send_email_async.delay')
    def test_tc_api_006_soft_delete_user_atomic_cleanup(self, mock_email, mock_notif):
        """TC-API-006: Атомарний Soft Delete — зняття з активних задач, збереження done, очищення ProjectMember."""
        project = Project.objects.create(
            key='CORE',
            name='CoreOps Platform',
            owner=self.admin,
        )
        ProjectMember.objects.create(
            project=project,
            user=self.member,
            role=ProjectMember.ROLE_MEMBER,
        )

        todo_task = Task.objects.create(
            project=project,
            reporter=self.admin,
            assignee=self.member,
            title='Активна задача To Do',
            status=Task.STATUS_TODO,
        )
        in_progress_task = Task.objects.create(
            project=project,
            reporter=self.admin,
            assignee=self.member,
            title='Активна задача In Progress',
            status=Task.STATUS_IN_PROGRESS,
        )
        done_task = Task.objects.create(
            project=project,
            reporter=self.admin,
            assignee=self.member,
            title='Завершена задача Done',
            status=Task.STATUS_DONE,
        )

        # Крок А: Деактивація користувача Адміном
        self.client.force_authenticate(user=self.admin)
        response_delete = self.client.delete(f'/api/v1/users/{self.member.id}/')

        self.assertEqual(response_delete.status_code, status.HTTP_200_OK)
        self.assertEqual(response_delete.data['details']['unassigned_tasks'], 2)
        self.assertEqual(response_delete.data['details']['removed_from_projects'], 1)

        # Перевірка Soft Delete та очищення робочих хвостів
        self.member.refresh_from_db()
        todo_task.refresh_from_db()
        in_progress_task.refresh_from_db()
        done_task.refresh_from_db()

        self.assertFalse(self.member.is_active)
        self.assertIsNone(todo_task.assignee)
        self.assertIsNone(in_progress_task.assignee)
        self.assertEqual(done_task.assignee, self.member)
        self.assertFalse(ProjectMember.objects.filter(user=self.member).exists())

        # Крок Б: Спроба логіну деактивованим користувачем -> 401
        self.client.force_authenticate(user=None)
        response_login = self.client.post(
            '/api/v1/users/token/',
            {"email": "member@test.com", "password": "strongpassword123"},
        )
        self.assertEqual(response_login.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_deactivation_rbac_and_self_delete_protection(self):
        """Звичайний користувач не може видаляти юзерів (403), адмін не може видалити себе (400)."""
        self.client.force_authenticate(user=self.member)
        resp_forbidden = self.client.delete(f'/api/v1/users/{self.admin.id}/')
        self.assertEqual(resp_forbidden.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=self.admin)
        resp_self = self.client.delete(f'/api/v1/users/{self.admin.id}/')
        self.assertEqual(resp_self.status_code, status.HTTP_400_BAD_REQUEST)
