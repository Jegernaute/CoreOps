from unittest.mock import patch

from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from notifications.models import Notification
from projects.models import Project, ProjectMember
from tasks.models import Task

User = get_user_model()


class NotificationAPITests(APITestCase):

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='admin_notif',
            email='admin@test.com',
            password='123',
            first_name='Super',
            last_name='Admin',
        )
        self.boss = User.objects.create_user(
            username='boss_notif',
            email='boss@test.com',
            password='123',
            first_name='Oleg',
            last_name='Boss',
        )
        self.dev = User.objects.create_user(
            username='dev_notif',
            email='dev@test.com',
            password='123',
            first_name='Ivan',
            last_name='Dev',
        )

        self.project = Project.objects.create(
            name="Notif Project",
            key="NTF",
            owner=self.boss,
        )
        ProjectMember.objects.create(
            project=self.project, user=self.boss, role=ProjectMember.ROLE_OWNER
        )
        ProjectMember.objects.create(
            project=self.project, user=self.dev, role=ProjectMember.ROLE_MEMBER
        )

    @patch('notifications.signals.send_email_async.delay')
    @patch('notifications.signals.create_notification_async.delay')
    def test_task_assignment_triggers_async_notification_and_email(
        self, mock_create_notif, mock_send_email
    ):
        """Призначення задачі іншому виконавцю ставить у чергу In-App та Email, а самопризначення — ні."""
        self.client.force_authenticate(user=self.boss)

        # 1. Призначення задачі іншому користувачу -> обидва Celery-таски викликано по 1 разу
        resp = self.client.post(
            '/api/v1/tasks/',
            {
                "project": self.project.id,
                "title": "Налаштувати CI/CD",
                "assignee": self.dev.id,
            },
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)

        mock_create_notif.assert_called_once()
        notif_kwargs = mock_create_notif.call_args.kwargs
        self.assertEqual(notif_kwargs['user_id'], self.dev.id)
        self.assertEqual(notif_kwargs['notif_type'], 'info')
        self.assertIn("Налаштувати CI/CD", notif_kwargs['message'])

        mock_send_email.assert_called_once()
        email_kwargs = mock_send_email.call_args.kwargs
        self.assertEqual(email_kwargs['recipient_list'], [self.dev.email])
        self.assertIn("Налаштувати CI/CD", email_kwargs['message'])

        # 2. Самопризначення (boss -> boss) не має спамити сповіщеннями
        mock_create_notif.reset_mock()
        mock_send_email.reset_mock()

        self_resp = self.client.post(
            '/api/v1/tasks/',
            {
                "project": self.project.id,
                "title": "Власна задача",
                "assignee": self.boss.id,
            },
        )
        self.assertEqual(self_resp.status_code, status.HTTP_201_CREATED)
        mock_create_notif.assert_not_called()
        mock_send_email.assert_not_called()

    @patch('notifications.signals.send_email_async.delay')
    def test_invitation_creation_triggers_async_email(self, mock_send_email):
        """Створення інвайту через API викликає send_email_async.delay з токеном."""
        self.client.force_authenticate(user=self.admin)

        resp = self.client.post(
            '/api/v1/users/invite/',
            {"email": "newcomer@test.com"},
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        token = resp.data['token']

        mock_send_email.assert_called_once()
        email_kwargs = mock_send_email.call_args.kwargs
        self.assertEqual(email_kwargs['recipient_list'], ['newcomer@test.com'])
        self.assertIn(token, email_kwargs['message'])

    @patch('notifications.signals.send_email_async.delay')
    @patch('notifications.signals.create_notification_async.delay')
    def test_comment_triggers_in_app_notification_without_email(
        self, mock_create_notif, mock_send_email
    ):
        """Новий коментар надсилає In-App сповіщення виконавцю без зайвого Email."""
        task = Task.objects.create(
            project=self.project,
            title="Перевірити логи",
            reporter=self.boss,
            assignee=self.dev,
        )
        mock_create_notif.reset_mock()
        mock_send_email.reset_mock()

        self.client.force_authenticate(user=self.boss)
        resp = self.client.post(
            '/api/v1/tasks/comments/',
            {"task": task.id, "content": "Глянь, будь ласка, на проді"},
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)

        mock_create_notif.assert_called_once()
        self.assertEqual(mock_create_notif.call_args.kwargs['user_id'], self.dev.id)
        mock_send_email.assert_not_called()

    def test_user_sees_and_marks_read_only_own_notifications(self):
        """Ізоляція сповіщень: користувач бачить і позначає прочитаними лише свої записи."""
        dev_notif_1 = Notification.objects.create(
            recipient=self.dev,
            title="Сповіщення 1",
            message="Призначено задачу #1",
        )
        dev_notif_2 = Notification.objects.create(
            recipient=self.dev,
            title="Сповіщення 2",
            message="Новий коментар",
        )
        boss_notif = Notification.objects.create(
            recipient=self.boss,
            title="Чуже сповіщення",
            message="Тільки для керівника",
        )

        self.client.force_authenticate(user=self.dev)

        # 1. Список містить лише 2 сповіщення dev (без boss_notif)
        list_resp = self.client.get('/api/v1/notifications/')
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        returned_ids = {item['id'] for item in list_resp.data['results']}
        self.assertEqual(returned_ids, {dev_notif_1.id, dev_notif_2.id})

        # 2. Лічильник непрочитаних показує рівно 2
        count_resp = self.client.get('/api/v1/notifications/unread_count/')
        self.assertEqual(count_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(count_resp.data['unread_count'], 2)

        # 3. Спроба позначити чуже сповіщення прочитаним -> 404
        foreign_resp = self.client.patch(f'/api/v1/notifications/{boss_notif.id}/mark_read/')
        self.assertEqual(foreign_resp.status_code, status.HTTP_404_NOT_FOUND)
        boss_notif.refresh_from_db()
        self.assertFalse(boss_notif.is_read)

        # 4. Позначення одного власного сповіщення прочитаним -> 200
        mark_one = self.client.patch(f'/api/v1/notifications/{dev_notif_1.id}/mark_read/')
        self.assertEqual(mark_one.status_code, status.HTTP_200_OK)
        dev_notif_1.refresh_from_db()
        self.assertTrue(dev_notif_1.is_read)

        # 5. Масове mark_all_read закриває решту своїх (1 шт.), не чіпаючи boss_notif
        mark_all = self.client.post('/api/v1/notifications/mark_all_read/')
        self.assertEqual(mark_all.status_code, status.HTTP_200_OK)
        self.assertEqual(mark_all.data['updated_count'], 1)

        dev_notif_2.refresh_from_db()
        boss_notif.refresh_from_db()
        self.assertTrue(dev_notif_2.is_read)
        self.assertFalse(boss_notif.is_read)
