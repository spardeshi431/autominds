from rest_framework.routers import DefaultRouter

from .views import BookViewSet, MemberViewSet

router = DefaultRouter()
router.register("books", BookViewSet)
router.register("members", MemberViewSet)

urlpatterns = router.urls
