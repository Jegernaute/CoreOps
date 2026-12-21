from unittest.mock import patch

from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from projects.models import Project, ProjectMember
from tasks.models import Task, TaskChecklistItem, TaskComment

User = get_user_model()


class TaskAPITests(APITestCase):

    def setUp(self):
        # Ізолює тести від Celery/Redis на рівні всіх тестів класу
        patch('notifications.signals.send_email_async.delay').start()
        patch('notifications.signals.create_notification_async.delay').start()
        self.addCleanup(patch.stopall)

        # Користувачі різних ролей
        self.admin = User.objects.create_superuser(
            username='admin_user', email='admin@test.com', password='123'
        )
        self.boss = User.objects.create_user(
            username='boss_user', email='boss@test.com', password='123'
        )
        self.dev = User.objects.create_user(
            username='dev_user', email='dev@test.com', password='123'
        )
        self.viewer = User.objects.create_user(
            username='viewer_user', email='viewer@test.com', password='123'
        )

        # Проєкт і команда
        self.project = Project.objects.create(name="Task Project", key="TSK", owner=self.boss)
        ProjectMember.objects.create(project=self.project, user=self.boss, role=ProjectMember.ROLE_OWNER)
        ProjectMember.objects.create(project=self.project, user=self.dev, role=ProjectMember.ROLE_MEMBER)
        ProjectMember.objects.create(project=self.project, user=self.viewer, role=ProjectMember.ROLE_VIEWER)

        # Базові задачі в різних статусах
        self.task_todo = Task.objects.create(
            project=self.project,
            title="To Do Task",
            description="Детальний опис задачі",
            status=Task.STATUS_TODO,
            reporter=self.dev,
        )
        self.task_done = Task.objects.create(
            project=self.project,
            title="Done Task",
            status=Task.STATUS_DONE,
            reporter=self.dev,
        )
        self.task_in_progress = Task.objects.create(
            project=self.project,
            title="In Progress Task",
            status=Task.STATUS_IN_PROGRESS,
            reporter=self.dev,
        )

        self.comment = TaskComment.objects.create(
            task=self.task_todo,
            author=self.dev,
            content="Це коментар розробника",
        )

    def test_tc_api_003_delete_todo_task_by_author(self):
        """TC-API-003 (Smart Delete): Автор може видалити задачу в статусі To Do."""
        url = f'/api/v1/tasks/{self.task_todo.id}/'
        self.client.force_authenticate(user=self.dev)
        response = self.client.delete(url)

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Task.objects.filter(id=self.task_todo.id).exists())

    def test_tc_api_004_delete_done_task_protection(self):
        """TC-API-004 (Smart Delete): Задачу Done заборонено видаляти навіть власнику та адміну (403)."""
        url = f'/api/v1/tasks/{self.task_done.id}/'

        for privileged_user in (self.boss, self.admin):
            self.client.force_authenticate(user=privileged_user)
            response = self.client.delete(url)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.assertTrue(Task.objects.filter(id=self.task_done.id).exists())

    def test_tc_api_012_delete_in_progress_task_protection(self):
        """TC-API-012 (Smart Delete): Автор не може видалити задачу, яка вже в роботі (403)."""
        url = f'/api/v1/tasks/{self.task_in_progress.id}/'
        self.client.force_authenticate(user=self.dev)
        response = self.client.delete(url)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_tc_api_007_edit_other_person_comment(self):
        """TC-API-007: Редагувати коментар може лише його автор (403 для власника)."""
        url = f'/api/v1/tasks/comments/{self.comment.id}/'
        self.client.force_authenticate(user=self.boss)
        response = self.client.patch(url, {"content": "Я хакнув цей коментар"})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_tc_api_008_delete_comment_moderation(self):
        """TC-API-008: Власник проєкту може видаляти чужі коментарі (модерація)."""
        url = f'/api/v1/tasks/comments/{self.comment.id}/'
        self.client.force_authenticate(user=self.boss)
        response = self.client.delete(url)

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_viewer_cannot_create_edit_comment_or_be_assigned(self):
        """RBAC для viewer: читання (200), заборона створення/редагування/коментування (403) і призначення виконавцем (400)."""
        self.client.force_authenticate(user=self.viewer)

        # 1. Читання дозволено -> 200
        get_resp = self.client.get(f'/api/v1/tasks/{self.task_todo.id}/')
        self.assertEqual(get_resp.status_code, status.HTTP_200_OK)

        # 2. Створення задачі заборонено (TaskViewSet.perform_create) -> 403
        create_resp = self.client.post(
            '/api/v1/tasks/',
            {"project": self.project.id, "title": "Viewer Task"},
        )
        self.assertEqual(create_resp.status_code, status.HTTP_403_FORBIDDEN)

        # 3. Редагування задачі заборонено (CanEditTask) -> 403
        patch_resp = self.client.patch(
            f'/api/v1/tasks/{self.task_todo.id}/',
            {"status": Task.STATUS_IN_PROGRESS},
        )
        self.assertEqual(patch_resp.status_code, status.HTTP_403_FORBIDDEN)

        # 4. Коментування заборонено (TaskCommentViewSet.perform_create) -> 403
        comment_resp = self.client.post(
            '/api/v1/tasks/comments/',
            {"task": self.task_todo.id, "content": "Спроба коментаря від viewer"},
        )
        self.assertEqual(comment_resp.status_code, status.HTTP_403_FORBIDDEN)

        # 5. Власник не може призначити viewer виконавцем (ні при створенні, ні при оновленні) -> 400
        self.client.force_authenticate(user=self.boss)

        assign_on_create = self.client.post(
            '/api/v1/tasks/',
            {
                "project": self.project.id,
                "title": "Task for Viewer",
                "assignee": self.viewer.id,
            },
        )
        self.assertEqual(assign_on_create.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('assignee', assign_on_create.data)

        assign_on_update = self.client.patch(
            f'/api/v1/tasks/{self.task_todo.id}/',
            {"assignee": self.viewer.id},
        )
        self.assertEqual(assign_on_update.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('assignee', assign_on_update.data)

    def test_cannot_move_to_review_or_done_with_uncompleted_checklist(self):
        """Захист чеклістів: заборона переведення в review/done із невиконаними пунктами (400)."""
        checklist_item = TaskChecklistItem.objects.create(
            task=self.task_in_progress,
            content="Написати юніт-тести",
            is_completed=False,
        )
        url = f'/api/v1/tasks/{self.task_in_progress.id}/'
        self.client.force_authenticate(user=self.dev)

        # 1. Спроба перевести в review -> 400
        resp_review = self.client.patch(url, {"status": Task.STATUS_REVIEW})
        self.assertEqual(resp_review.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('status', resp_review.data)

        # 2. Спроба перевести в done -> 400
        resp_done = self.client.patch(url, {"status": Task.STATUS_DONE})
        self.assertEqual(resp_done.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('status', resp_done.data)

        # 3. Після завершення чекліста перехід у done дозволяється -> 200
        checklist_item.is_completed = True
        checklist_item.save()

        resp_ok = self.client.patch(url, {"status": Task.STATUS_DONE})
        self.assertEqual(resp_ok.status_code, status.HTTP_200_OK)
        self.task_in_progress.refresh_from_db()
        self.assertEqual(self.task_in_progress.status, Task.STATUS_DONE)

    def test_dynamic_serializers_list_vs_detail(self):
        """Динамічні серіалізатори: у списку є comments_count без description, у деталях — повний об'єкт."""
        self.client.force_authenticate(user=self.dev)

        # 1. Список (TaskListSerializer)
        list_resp = self.client.get('/api/v1/tasks/')
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        todo_item = next(item for item in list_resp.data['results'] if item['id'] == self.task_todo.id)

        self.assertEqual(todo_item['comments_count'], 1)
        self.assertIn('resources_count', todo_item)
        self.assertNotIn('description', todo_item)
        self.assertNotIn('comments', todo_item)
        self.assertNotIn('checklist', todo_item)

        # 2. Деталі (TaskDetailSerializer)
        detail_resp = self.client.get(f'/api/v1/tasks/{self.task_todo.id}/')
        self.assertEqual(detail_resp.status_code, status.HTTP_200_OK)

        self.assertEqual(detail_resp.data['description'], "Детальний опис задачі")
        self.assertEqual(len(detail_resp.data['comments']), 1)
        self.assertIn('resources', detail_resp.data)
        self.assertIn('checklist', detail_resp.data)
        self.assertIn('reporter_details', detail_resp.data)

    def test_cursor_pagination_returns_20_items_and_next_cursor(self):
        """Курсорна пагінація: повертає 20 записів на першій сторінці та валідний курсор next."""
        # У setUp вже створено 3 задачі, додає ще 22 -> разом 25
        for i in range(22):
            Task.objects.create(
                project=self.project,
                title=f"Bulk Task #{i}",
                status=Task.STATUS_TODO,
                reporter=self.dev,
            )

        self.client.force_authenticate(user=self.dev)
        page1 = self.client.get('/api/v1/tasks/')
        self.assertEqual(page1.status_code, status.HTTP_200_OK)
        self.assertEqual(len(page1.data['results']), 20)
        self.assertIsNotNone(page1.data['next'])
        self.assertIsNone(page1.data['previous'])
        self.assertIn('cursor=', page1.data['next'])

        # Перевіряє другу сторінку за курсором next
        page2 = self.client.get(page1.data['next'])
        self.assertEqual(page2.status_code, status.HTTP_200_OK)
        self.assertEqual(len(page2.data['results']), 5)
        self.assertIsNone(page2.data['next'])

        # Жодних дублікатів між сторінками
        page1_ids = {t['id'] for t in page1.data['results']}
        page2_ids = {t['id'] for t in page2.data['results']}
        self.assertEqual(len(page1_ids & page2_ids), 0)
