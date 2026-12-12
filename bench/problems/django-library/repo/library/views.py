from rest_framework import viewsets

from .models import Book, Member
from .serializers import BookSerializer, MemberSerializer


class BookViewSet(viewsets.ModelViewSet):
    queryset = Book.objects.order_by("id")
    serializer_class = BookSerializer


class MemberViewSet(viewsets.ModelViewSet):
    queryset = Member.objects.order_by("id")
    serializer_class = MemberSerializer
